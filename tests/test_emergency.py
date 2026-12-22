"""Emergencies while the main machine is dead (lib/sbemergency.py): the copy of the sign-in, one message per outage."""
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402
import sbemergency as E  # noqa: E402

BOXES = {"birchbox": "100.64.0.1", "elmbox": "100.64.0.3", "oakbox": "100.64.0.2"}   # birchbox is the main machine
CARD = {"token": "123456789:" + "A" * 35, "chat": 42}
NOW = 1_800_000_000


def load_recovery():
    path = os.path.join(sbtestenv.LIB, "sharedbox-recovery")
    loader = importlib.machinery.SourceFileLoader("sbrecovery_emergency", path)
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(m)
    return m


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(dir=sbtestenv.TMP)
        for name, value in dict(CARD="card/telegram.json", DIR="", LEDGER="phone.json", PEER_FILE="standby.json",
                                SENT="sent.json").items():
            self.patch(E, name, os.path.join(self.d, value))
        self.patch(sb, "boxes", lambda cfg: BOXES)
        self.calls = []

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)


class Copy(Base):
    def push(self, cfg, now=NOW, ok=lambda m: True, **kw):
        def ask(m, op, args):
            self.calls.append((m, args))
            return {"ok": ok(m)}
        return E.push(cfg, "birchbox", ask, now, **kw)

    def test_off_by_default_and_never_used_tells_nobody(self):
        self.assertEqual(sb.DEFAULTS["EMERGENCY_STANDBY"], "")
        self.push(dict(sb.DEFAULTS))
        self.assertEqual((self.calls, os.listdir(self.d)), ([], []))

    def test_only_the_standby_gets_the_copy_and_a_silent_machine_is_tried_again(self):
        self.patch(E, "make_card", lambda cfg: CARD)
        cfg = {"EMERGENCY_STANDBY": "oakbox"}
        self.assertEqual(self.push(cfg, ok=lambda m: m != "elmbox")["left"], ["elmbox"])
        self.assertEqual({m: "card" in a for m, a in self.calls}, {"oakbox": True, "elmbox": False})
        with open(E.SENT) as f:
            self.assertNotIn(CARD["token"], f.read())
        self.calls.clear()
        self.push(cfg, NOW + 60)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.push(cfg, NOW + E.RETRY + 1)["left"], [])
        self.assertEqual([m for m, _ in self.calls], ["elmbox"])
        self.calls.clear()
        self.push(cfg, NOW + E.FRESH + 60)              # a fresh copy a day
        self.assertEqual([m for m, _ in self.calls], ["oakbox"])
        self.calls.clear()
        self.push({"EMERGENCY_STANDBY": ""}, NOW + E.FRESH + 120)   # off: everyone hears, no copy goes out
        self.assertEqual([(m, a) for m, a in self.calls], [("elmbox", {"name": ""}), ("oakbox", {"name": ""})])
        self.calls.clear()
        self.push({"EMERGENCY_STANDBY": "off"}, NOW + 3 * E.FRESH)
        self.assertEqual(self.calls, [])

    def test_off_reaches_everyone_even_when_the_main_machine_forgot_who_has_it(self):
        self.assertEqual(self.push({"EMERGENCY_STANDBY": "off"})["left"], [])
        self.assertEqual(self.calls, [("elmbox", {"name": ""}), ("oakbox", {"name": ""})])
        self.assertEqual(self.push({"EMERGENCY_STANDBY": ""}, ok=lambda m: m != "oakbox", force=True)["left"], ["oakbox"])
        self.calls.clear()
        self.push({"EMERGENCY_STANDBY": ""}, NOW + E.RETRY + 1)   # and the one that was off, later
        self.assertEqual(self.calls, [("oakbox", {"name": ""})])

    def test_a_copy_nobody_renews_goes_by_itself(self):
        E.take({}, "oakbox", {"name": "oakbox", "card": CARD})
        E.expire(os.path.getmtime(E.CARD) + 86400)
        self.assertTrue(os.path.exists(E.CARD))
        E.expire(os.path.getmtime(E.CARD) + E.EXPIRES + 1)
        self.assertFalse(os.path.exists(E.CARD))

    def test_the_other_side_keeps_it_only_as_the_standby(self):
        self.assertTrue(E.take({}, "oakbox", {"name": "oakbox", "card": CARD})["card"])
        self.assertEqual([os.stat(p).st_mode & 0o777 for p in (E.CARD, os.path.dirname(E.CARD))], [0o600, 0o700])
        self.assertEqual(E.standby({}, False), "oakbox")
        self.assertFalse(E.take({}, "oakbox", {"name": "oakbox", "card": {"token": "x", "chat": 1}})["ok"])
        self.assertFalse(E.take({}, "oakbox", {"name": "stranger"})["ok"])
        E.take({}, "oakbox", {"name": "elmbox"})
        self.assertFalse(os.path.exists(E.CARD))
        E.take({}, "oakbox", {"name": ""})
        self.assertEqual(E.standby({}, False), "")


class OneMessage(Base):
    def setUp(self):
        super().setUp()
        self.broken = None

    def phone(self, now=NOW):
        def api(method, params):
            if self.broken:
                raise self.broken
            self.calls.append((method, params))
            return {"message_id": len(self.calls)}
        return E.Phone(CARD, os.path.join(self.d, "phone.json"), api, now)

    def sent(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def test_once_per_outage_and_back_is_written_into_it(self):
        for i in range(5):
            self.assertTrue(self.phone(NOW + i * 60).say("birchbox", "birchbox is down")["ok"])
        self.assertEqual(self.sent(), ["birchbox is down"])
        self.phone(NOW + 900).tick(set())
        self.phone(NOW + 960).tick({"birchbox"})
        self.phone(NOW + 1020).tick({"birchbox"})
        self.assertEqual([m for m, _ in self.calls], ["sendMessage", "editMessageText"])
        self.assertIn("birchbox is back", self.calls[-1][1]["text"])
        self.phone(NOW + 9000).say("birchbox", "birchbox is down")   # the next outage
        self.assertEqual(len(self.sent()), 2)

    def test_a_second_machine_down_joins_the_same_message(self):
        self.phone().say("birchbox", "birchbox is down")
        self.phone(NOW + 300).say("elmbox", "elmbox is down")
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("elmbox is down", self.calls[-1][1]["text"])

    def test_no_network_keeps_it_and_sends_it_once(self):
        self.broken = OSError("no route")
        self.assertTrue(self.phone().say("birchbox", "birchbox is down")["ok"])
        self.phone(NOW + 60).tick(set())
        self.broken = None
        self.phone(NOW + 120).tick(set())
        self.phone(NOW + 180).tick(set())
        self.phone(NOW + 180).say("birchbox", "birchbox is down")
        self.assertEqual(self.sent(), ["birchbox is down"])

    def test_back_before_it_could_leave_sends_nothing(self):
        self.broken = OSError("no route")
        self.phone().say("birchbox", "birchbox is down")
        self.broken = None
        self.phone(NOW + 60).tick({"birchbox"})
        self.assertEqual(self.calls, [])

    def test_refused_by_telegram_says_so(self):
        self.broken = RuntimeError("sendMessage: Forbidden")
        self.assertFalse(self.phone().say("birchbox", "x")["ok"])
        self.assertFalse(E.Phone({}, os.path.join(self.d, "phone.json")).say("birchbox", "x")["ok"])


class Route(Base):
    """deliver_once: the main machine first, then the standby, then this machine's inbox as before."""

    def deliver(self, me, down, answers, level="critical", standby="oakbox", kind="down"):
        r = load_recovery()
        said, inbox = [], []
        self.patch(r, "me", lambda cfg: me)
        self.patch(r, "main_machine", lambda cfg: "birchbox")
        self.patch(r, "t3_alert", lambda *a: [])
        self.patch(r, "owner_pw", lambda cfg: type("P", (), {"pw_name": "ada"})())
        self.patch(r, "phone_say", lambda *a: said.append("here") or {"ok": True})
        self.patch(r, "ask", lambda cfg, to, op, args, timeout=0: said.append((to, args.get("phone") is True))
                   or {"ok": answers.get(to, False)})
        self.patch(E, "standby", lambda cfg, primary: standby)
        import sbmsg
        self.patch(sbmsg, "deliver_system", lambda *a, **k: inbox.append(a))
        r.deliver_once({}, {"kind": kind, "level": level}, "t", "x", down)
        return said, len(inbox)

    def test_the_main_machine_takes_it_when_it_lives(self):
        self.assertEqual(self.deliver("elmbox", "oakbox", {"birchbox": True}), ([("birchbox", False)], 0))

    def test_a_dead_main_machine_means_the_standby(self):
        self.assertEqual(self.deliver("elmbox", "birchbox", {"oakbox": True}), ([("oakbox", True)], 0))
        self.assertEqual(self.deliver("oakbox", "birchbox", {}), (["here"], 0))

    def test_else_the_inbox_here_as_before(self):
        self.assertEqual(self.deliver("elmbox", "birchbox", {}), ([("oakbox", True)], 1))
        self.assertEqual(self.deliver("elmbox", "birchbox", {}, standby=""), ([], 1))
        self.assertEqual(self.deliver("elmbox", "birchbox", {}, level="normal", kind="back"), ([], 1))

    def test_trouble_a_machine_answers_through_is_an_agents_not_a_message(self):
        r, asked, inbox, threads = load_recovery(), [], [], []
        d = os.path.join(self.d, "alerts")
        import sbmsg
        for obj, name, value in ((r, "ALERTS", d), (r, "me", lambda cfg: "oakbox"), (r, "main_machine", lambda cfg: "birchbox"),
                                 (r, "event", lambda *a, **k: None), (r, "owner_pw", lambda cfg: type("P", (), {"pw_name": "ada", "pw_gid": 0})()),
                                 (r, "t3_alert", lambda *a, **k: threads.append(a) or ["t3"]), (r, "notify_peers", lambda *a: {}),
                                 (sbmsg, "deliver_system", lambda *a, **k: inbox.append(a)),
                                 (r, "ask", lambda cfg, to, op, args=None, timeout=0: asked.append((to, args["kind"])) or {"ok": self.up})):
            self.patch(obj, name, value)
        on = {"PROBLEM_AGENT": "on", "TELEGRAM_TOKEN_FILE": "/nowhere"}
        self.up = True
        r.alert(on, "fallback-boot", "t", "x")
        self.assertEqual((asked, threads, inbox), ([("birchbox", "fallback-boot")], [], []))
        self.up = False                                       # the main machine is off: a thread here
        for day in range(5):
            r.alert(on, "boot-check", "t", "x", aid=f"c{day}", ts=NOW + day * 86400)
        self.assertEqual((len(threads) >= 3, len(inbox)), (True, 2))   # every day for days: the owner after all
        self.assertIn("Tell any agent", str(inbox[0]))
        inbox.clear()
        for day in range(9):
            r.alert(on, "recovery-login", "t", "x", aid=f"l{day}", ts=NOW + day * 86400)
        self.assertEqual(inbox, [])
        r.alert(dict(on, PROBLEM_AGENT="off"), "heal", "t", "x")
        self.assertEqual(len(inbox), 1)

    def test_an_update_that_waits_is_an_agents_too(self):
        r, sent = load_recovery(), []
        noon = r.time.mktime((2026, 12, 21, 12, 0, 0, 0, 0, -1))
        waits = {"update": {"nights": r.rec.WAIT_NIGHTS, "why": "w", "fix": "f", "since": int(noon) - 9 * 86400}}
        for obj, name, value in ((r, "WAITING_TOLD_JSON", os.path.join(self.d, "told.json")), (r, "boxes", lambda cfg: {}),
                                 (r, "me", lambda cfg: "birchbox"), (r.rec, "read_waits", lambda *a: waits),
                                 (r.rec, "waiting_message", lambda w: ("t", "x")),
                                 (r, "alert", lambda cfg, kind, *a, **k: sent.append(kind))):
            self.patch(obj, name, value)
        r.tell_waiting({"PROBLEM_AGENT": "on"}, noon)
        self.assertEqual(sent, [])
        r.tell_waiting({}, noon)
        self.assertEqual(sent, ["waiting"])

    def test_an_agent_first_when_another_machine_is_off_then_one_step_for_the_owner(self):
        r, sent = load_recovery(), []
        cfg = {"PROBLEM_AGENT": "on"}
        main = ["birchbox"]
        clock = [NOW]
        for name, value in (("WATCH_JSON", os.path.join(self.d, "watch.json")), ("MAINT_VIEW_JSON", os.path.join(self.d, "mv.json")),
                            ("PEERS_JSON", os.path.join(self.d, "peers.json")), ("me", lambda cfg: "elmbox"), ("boxes", lambda cfg: BOXES),
                            ("on", lambda cfg, k: True), ("housekeeping", lambda *a: None), ("main_machine", lambda cfg: main[0]),
                            ("peer_marks", lambda cfg, now: {}), ("maint_now", lambda *a: {}), ("holds_now", set),
                            ("event", lambda *a, **k: None), ("repair_peer", lambda *a: ""), ("probe", lambda *a: {}),
                            ("diag_text", lambda *a: "jargon"), ("tailscale_peers", lambda bx: self.net),
                            ("alert", lambda cfg, kind, title, text, **k: sent.append((clock[0] - NOW, kind, text)))):
            self.patch(r, name, value)
        self.patch(r.time, "time", lambda: clock[0])
        up = {"_self": {"online": True}}
        for off in ("oakbox", "birchbox"):
            sent.clear()
            main[0] = "birchbox"
            # elmbox reports: the first in BOXES order that is online
            self.net = dict(up, **{m: {"online": m == "elmbox"} for m in BOXES})
            try:
                os.unlink(r.WATCH_JSON)
            except OSError:
                pass
            if off == "oakbox":
                main[0] = "elmbox"
            for minute in range(0, 200):
                clock[0] = NOW + minute * 60
                r.cmd_watch(cfg, None)
            mine = [(t // 60, k) for t, k, text in sent if off in text]
            self.assertEqual(mine, [(40, "agent-down"), (120, "down")] if off == "oakbox" else [(40, "down")])
            said = next(text for _, k, text in sent if off in text and k == "down")
            self.assertIn("Press its power button", said)
            self.assertNotIn("jargon", said)

    def test_back_closes_only_what_said_it_was_down(self):
        import sbmsg
        r, done = load_recovery(), []
        rows = [{"id": t, "title": t, "from": sbmsg.SYSTEM_SENDER, "brief": {"via": "sharedbox-recovery", "machine": m}}
                for t, m in (("oakbox is down", "oakbox"), ("oakbox didn't come back from its restart", "oakbox"),
                             ("Someone signed in to oakbox", "oakbox"), ("elmbox is down", "elmbox"))]
        self.patch(sbmsg, "list_dir", lambda d: rows)
        self.patch(sbmsg, "root_done", lambda o, root: set())
        self.patch(sbmsg, "mark_done", lambda o, ids, root: done.extend(ids))
        r.close_down_messages("ada", "oakbox")
        self.assertEqual(done, [x["id"] for x in rows[:2]])
        done.clear()
        r.close_down_messages("ada", "oakbox", "Someone signed in to oakbox")
        self.assertEqual(done, ["Someone signed in to oakbox"])

    def test_only_the_main_machine_may_choose_and_kinds_are_fixed(self):
        r = load_recovery()
        self.patch(r, "me", lambda cfg: "oakbox")
        self.patch(r, "boxes", lambda cfg: BOXES)
        self.patch(r, "main_machine", lambda cfg: "birchbox")
        import io
        from contextlib import redirect_stdout
        for frm, op, args in (("elmbox", "standby", {"name": "oakbox", "card": CARD}),
                              ("elmbox", "alert", {"phone": True, "kind": "ad", "title": "t"})):
            out = io.StringIO()
            with mock.patch.object(r.sys, "stdin", io.StringIO(json.dumps({"op": op, "from": frm, "args": args}))), \
                    redirect_stdout(out):
                r.cmd_peer_op({}, None)
            self.assertFalse(json.loads(out.getvalue())["ok"])
        self.assertFalse(os.path.exists(E.CARD))


if __name__ == "__main__":
    unittest.main()
