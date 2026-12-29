"""sbtelegram: linking with a one-time code, commands, buttons, replies and pushing new messages (no network)."""
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import sbmsg  # noqa: E402
import sbtelegram as tg  # noqa: E402


class FakeSb:
    STATE_DIR = ""
    events = []

    @staticmethod
    def log_event(kind, user=None, **kw):
        FakeSb.events.append((kind, user))

    @staticmethod
    def friend_users():
        return {"alice": {"status": "active", "login": "alice@x.io"}, "bob": {"status": "active"}}


class Api:
    def __init__(self):
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        return {}

    def texts(self, chat=None):
        return [p["text"] for m, p in self.calls if m == "sendMessage" and (chat is None or p["chat_id"] == chat)]


class BotTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.mail = os.path.join(self.d, "mail")
        self.where = os.path.join(self.d, "where.json")
        self.store = tg.Store(os.path.join(self.d, "tg"), lambda u: {"alice": 1, "bob": 2, "root": 0}.get(u))
        self.api = Api()
        self.t = 1_800_000_000
        self.delivered = []

        def deliver(user, req):
            self.delivered.append((user, req))
            return sbmsg.deliver(user, req, {"alice", "bob"}, now=self.t, root=self.mail, as_root=False)
        self.bot = tg.Bot(FakeSb, {}, self.store, self.api, lambda: ["alice", "bob"], deliver,
                          mail_root=self.mail, now=lambda: self.t, as_root=False, where_path=self.where)
        orig = tg.sbwhere.load
        self.addCleanup(setattr, tg.sbwhere, "load", orig)
        tg.sbwhere.load = lambda p=None: orig(p or self.where)

    def text(self, chat, text, username="al"):
        self.bot.handle({"message": {"chat": {"id": chat, "type": "private"}, "from": {"username": username},
                                     "text": text}})

    def link(self, user="alice", chat=11):
        code = tg.new_code(self.store, user, now=self.t)
        self.text(chat, f"/start {code}")
        return code

    def send(self, frm, to, title, level="normal"):
        return sbmsg.deliver(frm, {"to": to, "title": title, "level": level, "brief": {"context": "ctx here"}},
                             {"alice", "bob"}, now=self.t, root=self.mail, as_root=False)

    CODE = {"ok": True, "box": "birchbox", "address": "https://birchbox.tn.ts.net:40000", "code": "ABC123", "lasts": "1 hour",
            "ts_login": "", "email": "alice@example.net"}

    def ask_phone(self, text="/phone", chat=11, answer=None):
        self.bot.phone = lambda user, session: dict(answer or self.CODE, asked=user)
        before = len(self.api.calls)
        self.bot.api = lambda m, p: self.api(m, p) or {"message_id": 77}
        self.text(chat, text)
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon:
                t.join(5)
        return [p["text"] for m, p in self.api.calls[before:] if m == "sendMessage"]

    def test_phone_code_only_for_a_connected_chat(self):
        self.assertNotIn("ABC123", "".join(self.ask_phone()))
        self.link()
        for text in ("/phone", "Connect my phone please"):
            card = self.ask_phone(text)[-1]
            for part in ("<code>https://birchbox.tn.ts.net:40000</code>", "<code>ABC123</code>", "within 1 hour",
                         "alice@example.net"):
                self.assertIn(part, card)
            self.assertNotIn("/pair", card)  # a link gets tapped, and the browser then uses up the code
        self.assertIn("no such luck", self.ask_phone(answer={"error": "no such luck"})[-1])
        self.bot.members = lambda: ["bob"]  # alice was suspended
        self.assertNotIn("ABC123", "".join(self.ask_phone()))

    def test_phone_code_message_is_deleted_when_the_code_ran_out(self):
        self.link()
        self.ask_phone()
        self.bot.drop_phone_cards()
        self.assertNotIn("deleteMessage", [m for m, _ in self.api.calls])
        self.t += tg.PHONE_HOURS * 3600
        self.bot.drop_phone_cards()
        self.bot.drop_phone_cards()
        self.assertEqual([p for m, p in self.api.calls if m == "deleteMessage"], [{"chat_id": 11, "message_id": 77}])

    def test_phone_step_runs_outside_the_bots_unit(self):
        sbtestenv.load_admin()
        import sbadmintelegram as at
        out = unittest.mock.Mock(stdout='a warning\n{"code": "ABC123"}\n')
        with unittest.mock.patch.object(at.subprocess, "run", return_value=out) as ran:
            self.assertEqual(at.outside({}, "telegram-phone", "alice"), {"code": "ABC123"})
            at.outside({}, "telegram-chat", "alice", '{"text": "a secret plan"}')
        self.assertNotIn("secret", str(ran.call_args[0]))
        self.assertIn("secret", ran.call_args[1]["input"])
        argv, kw = ran.call_args_list[0][0][0], ran.call_args_list[0][1]
        self.assertEqual((argv[0], argv[-2:], kw["capture_output"]), ("systemd-run", ["telegram-phone", "alice"], True))
        self.assertIn("--pipe", argv)

    def test_an_admin_account_needs_an_unlocked_chat_right_before_anything_runs(self):
        sbtestenv.load_admin()
        import sbadmintelegram as at
        ran = []

        def as_user(pw, cmd, **kw):
            ran.append(cmd)
            return unittest.mock.Mock(returncode=0, stdout='{"ok": true, "code": "ABC123"}')
        self.bot.members = lambda: ["root"]
        self.link("root")
        with unittest.mock.patch.object(at, "as_user", as_user), \
             unittest.mock.patch.object(at, "tg_store", lambda: self.store), \
             unittest.mock.patch.object(at.sbmsg, "recipients", lambda sb, cfg: ["root"]), \
             unittest.mock.patch.object(at.sb, "friend_users", return_value={"alice": {}}), \
             unittest.mock.patch.object(at.sb, "owner_site_t3", return_value=(None, None)), \
             unittest.mock.patch.object(at.sb, "owner_account", return_value=None):
            cfg = {"ADMIN_USERS": "root"}
            self.assertEqual([at.needs_pin(cfg, u) for u in ("root", "stranger", "alice")], [True, True, False])
            for user in ("root", "alice"):  # no PIN yet; not connected
                self.assertIn("error", at.phone_code_here(cfg, user, self.store.session(11)))
                self.assertIn("error", at.chat_here(cfg, user, '{"op": "send", "text": "x"}'))
            self.assertEqual(ran, [])
            self.store.put("pins", {"root": {"uid": 0, "open": {"session": self.store.session(11), "chat": 11, "last": at.time.time()}}})
            self.assertEqual(at.phone_code_here(cfg, "root", self.store.session(11))["code"], "ABC123")
            self.assertIn("error", at.chat_here(cfg, "root", '{"op": "send", "session": "old"}'))
            self.assertIn("error", at.phone_code_here(cfg, "root", "old"))
            req = {"op": "send", "text": "a secret plan", "session": self.store.session(11)}
            self.assertTrue(at.chat_here(cfg, "root", tg.json.dumps(req))["ok"])
            self.assertNotIn("secret", str(ran))

    def test_username_reuse_invalidates_links_codes_and_alerts(self):
        self.link()
        code = tg.new_code(self.store, "alice", now=self.t)
        self.store.uid = lambda u: 44
        self.assertFalse(tg.status(self.store, "alice")["linked"])
        self.text(12, "/start " + code)
        self.assertIsNone(tg.user_for_chat(self.store, 12))
        self.send("bob", "alice", "Private", level="high")
        self.bot.push_new()
        self.text(11, "/inbox")
        self.assertNotIn("Private", "".join(self.api.texts(11)))
        self.store.put("links", {"alice": {"chat": 11}})
        self.assertIsNone(tg.user_for_chat(self.store, 11))

    def test_suspension_stops_inbox_notifications_and_pending_codes(self):
        self.link()
        code = tg.new_code(self.store, "alice", now=self.t)
        self.bot.members = lambda: ["bob"]
        self.send("bob", "alice", "Private", level="high")
        self.bot.push_new()
        self.text(11, "/inbox")
        self.text(12, "/start " + code)
        self.assertIsNone(tg.user_for_chat(self.store, 12))
        self.assertNotIn("Private", "".join(self.api.texts(11)))

    def test_link_with_code_once(self):
        code = self.link()
        self.assertEqual(tg.status(self.store, "alice")["linked"], True)
        self.assertEqual(tg.status(self.store, "alice")["handle"], "@al")
        self.assertIn("Connected to", self.api.texts(11)[-1])
        self.text(12, f"/start {code}")  # a second chat can't reuse it
        self.assertIn("expired or was already used", self.api.texts(12)[-1])
        self.assertIsNone(tg.user_for_chat(self.store, 12))

    def test_expired_code(self):
        code = tg.new_code(self.store, "alice", now=self.t - tg.CODE_TTL - 1)
        self.text(11, f"/start {code}")
        self.assertFalse(tg.status(self.store, "alice")["linked"])

    def test_unlinked_chat_only_gets_how_to_connect(self):
        self.text(99, "/where bob")
        self.assertIn("isn't connected", self.api.texts(99)[-1])

    def test_groups_are_ignored(self):
        self.bot.handle({"message": {"chat": {"id": -5, "type": "group"}, "from": {}, "text": "/start x"}})
        self.assertEqual(self.api.calls, [])

    def test_away_where_back(self):
        self.link()
        self.text(11, "/away in class till 3pm")
        self.assertIn("In class".lower(), self.api.texts(11)[-1].lower())
        self.text(11, "/where alice")
        self.assertIn("until", self.api.texts(11)[-1])
        self.text(11, "/back")
        self.text(11, "/where al")
        self.assertIn("no status set", self.api.texts(11)[-1])

    def test_split_away(self):
        self.assertEqual(tg.split_away("asleep back 9am"), ("asleep", "9am"))
        self.assertEqual(tg.split_away("on the back porch"), ("on the back porch", None))

    def test_push_new_only_after_link_and_respects_quiet(self):
        self.send("bob", "alice", "Before linking")
        self.t += 10
        self.link()
        self.api.calls.clear()
        self.t += 10
        self.send("bob", "alice", "Low one", level="low")
        self.text(11, "/loud")
        self.api.calls.clear()
        self.bot.push_new()
        self.assertEqual(len(self.api.texts(11)), 1)
        self.assertIn("Low one", self.api.texts(11)[0])
        self.bot.push_new()  # nothing twice
        self.assertEqual(len(self.api.texts(11)), 1)
        self.text(11, "/quiet")
        self.t += 10
        self.send("bob", "alice", "Another low", level="low")
        self.send("bob", "alice", "Urgent one", level="critical")
        sbmsg.deliver("bob", {"to": "alice", "title": "Due soon", "due": self.t + 3600, "brief": {"context": "c"}},
                      {"alice", "bob"}, now=self.t, root=self.mail, as_root=False)
        self.api.calls.clear()
        self.bot.push_new()
        self.assertEqual(sorted(t.split("<b>")[-1].split("<")[0] for t in self.api.texts(11)),
                         ["Due soon", "Urgent one"])

    def test_delivery_retries_after_newer_messages_and_restart(self):
        self.link()
        self.t += 10
        self.send("bob", "alice", "First", level="critical")
        with unittest.mock.patch.object(self.bot, "send", side_effect=OSError("network")):
            self.bot.push_new()
        self.t += 10
        self.send("bob", "alice", "Second", level="critical")
        self.bot.push_new()
        self.assertIn("Second", self.api.texts()[-1])
        self.bot.store = tg.Store(self.store.d, self.store.uid)
        self.t += 25
        self.bot.push_new()
        self.bot.push_new()
        self.assertIn("First", self.api.texts()[-1])
        self.assertEqual(sum("First" in text for text in self.api.texts()), 1)

    def test_restart_between_dispatch_and_ack_never_runs_an_update_twice(self):
        offsets = []
        def poll(method, params):
            if method == "getMe":
                return {"id": 77, "username": "bot"}
            if method == "getUpdates":
                offsets.append(params["offset"])
                if len(offsets) > 2:
                    raise _Stop()
                return [{"update_id": 81}]
        with unittest.mock.patch.object(self.bot.chat, "resume"), \
                unittest.mock.patch.object(self.bot, "handle", side_effect=_Stop) as handle:
            for _ in range(2):
                with self.assertRaises(_Stop):
                    tg.run(self.bot, poll, os.path.join(self.d, "info"), log=lambda m: None)
            handle.assert_called_once()
            self.assertEqual(offsets, [None, 82, 82])

    def test_long_poll_failure_still_pushes_alerts(self):
        self.link()
        self.send("bob", "alice", "Drive offline", level="critical")
        def poll(method, params):
            if method == "getMe":
                return {"id": 77, "username": "bot"}
            if method == "getUpdates":
                raise TimeoutError()
        def stop(_):
            raise _Stop()
        with unittest.mock.patch.object(self.bot.chat, "resume"), self.assertRaises(_Stop):
            tg.run(self.bot, poll, os.path.join(self.d, "info"), sleep=stop, log=lambda m: None)
        self.assertIn("Drive offline", self.api.texts(11)[-1])

    def test_buttons_done_and_reply(self):
        self.link()
        mid = self.send("bob", "alice", "Fix CI")["id"]
        self.bot.handle({"callback_query": {"id": "q1", "data": f"done:{mid}", "message": {"chat": {"id": 11}}}})
        self.assertEqual(self.delivered[-1], ("alice", {"action": "msg", "reply_to": mid, "status": "done"}))
        self.bot.handle({"callback_query": {"id": "q2", "data": f"reply:{mid}", "message": {"chat": {"id": 11}}}})
        self.text(11, "on it after lunch")
        user, req = self.delivered[-1]
        self.assertEqual((user, req["reply_to"], req["title"]), ("alice", mid, "on it after lunch"))
        bob_inbox = sbmsg.list_dir(os.path.join(self.mail, "bob"))
        self.assertEqual(sorted(m.get("status") or m["title"] for m in bob_inbox), ["done", "on it after lunch"])

    def test_done_is_shared_with_box_msg_and_the_dashboard(self):
        """Done in Telegram clears the message for `box msg`/the dashboard (root's mirror in the mail folder);
        done or archived there hides it from /inbox here, though the bot can't read anyone's home."""
        self.link()
        x = self.send("bob", "alice", "Fix CI")["id"]
        y = self.send("bob", "alice", "Review PR")["id"]
        self.bot.handle({"callback_query": {"id": "q1", "data": f"done:{x}", "message": {"chat": {"id": 11}}}})
        self.assertIn(x, sbmsg.root_done("alice", self.mail))
        home = os.path.join(self.d, "home-alice")
        st = sbmsg.load_state(home, "alice", root=self.mail)
        self.assertIn(x, st["done"])
        self.assertNotIn(y, st["done"])
        self.api.calls.clear()
        self.text(11, "/inbox")
        self.assertEqual([t for t in self.api.texts(11) if "Fix CI" in t], [])
        self.assertTrue([t for t in self.api.texts(11) if "Review PR" in t])
        sbmsg.mark_done("alice", [y], now=self.t, root=self.mail, as_root=False)  # archived on the dashboard
        self.api.calls.clear()
        self.text(11, "/inbox")
        self.assertEqual(self.api.texts(11), ["Nothing waiting for you."])
        sbmsg.mark_done("alice", [y], done=False, root=self.mail, as_root=False)  # box msg unarchive
        self.assertNotIn(y, sbmsg.root_done("alice", self.mail))
        st = sbmsg.load_state(home, "alice", root=self.mail)
        self.assertEqual(sbmsg.unmirrored(dict(st, done=dict(st["done"], **{y: 1})), {x, y}), [y])
        self.assertEqual(sbmsg.mark_done("alice", ["../x", 5], root=self.mail, as_root=False), {"ok": True})
        self.assertEqual(set(sbmsg.root_done("alice", self.mail)), {x})
        self.assertFalse(sbmsg.mark_done("nobody", [x], root=self.mail, as_root=False)["ok"])

    def test_button_on_someone_elses_message_refused(self):
        self.link()
        mid = self.send("alice", "bob", "Not yours")["id"]
        self.bot.handle({"callback_query": {"id": "q", "data": f"done:{mid}", "message": {"chat": {"id": 11}}}})
        self.assertEqual(self.delivered, [])

    def test_card_escapes_html(self):
        m = {"id": "abc", "from": "bob", "title": "<b>x</b>", "level": "high", "brief": {"context": "a < b"}}
        t = tg.card_text(m, self.t, people={})
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", t)
        self.assertIn("a &lt; b", t)

    def test_stop_unlinks(self):
        self.link()
        self.text(11, "/stop")
        self.assertFalse(tg.status(self.store, "alice")["linked"])

    def test_read_token(self):
        p = os.path.join(self.d, "tok")
        with open(p, "w") as f:
            f.write("123456789:" + "A" * 35 + "\n")
        self.assertTrue(tg.read_token(p))
        with open(p, "w") as f:
            f.write("nope")
        self.assertIsNone(tg.read_token(p))


class _Stop(BaseException):
    pass


class BootNetwork(unittest.TestCase):
    """Right after a reboot DNS can fail for well over 10 s: startup waits for it instead of crashing."""

    def run_boot(self, fails):
        import urllib.error
        t = [0.0]
        calls = []

        def api(method, params):
            calls.append(method)
            if method == "getMe" and calls.count("getMe") <= fails:
                raise urllib.error.URLError(OSError(-3, "Temporary failure in name resolution"))
            if method == "getUpdates":
                raise _Stop()
            return {"username": "b"} if method == "getMe" else True

        def sleep(s):
            t[0] += s

        with tempfile.TemporaryDirectory() as d:
            try:
                tg.run(None, api, os.path.join(d, "info.json"), log=lambda m: None, sleep=sleep,
                       clock=lambda: t[0])
            except _Stop:
                return "running", t[0]

    def test_waits_through_slow_dns_at_boot(self):
        state, waited = self.run_boot(fails=6)          # 2+4+8+15+15+15 = 59 s without names
        self.assertEqual(state, "running")
        self.assertEqual(waited, 59)

    def test_gives_up_when_the_network_stays_down(self):
        import urllib.error
        with self.assertRaises(urllib.error.URLError):
            self.run_boot(fails=1000)


if __name__ == "__main__":
    unittest.main()
