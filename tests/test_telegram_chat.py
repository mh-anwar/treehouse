"""Agent chat in Telegram: the bot's side (sbtgchat, with a scripted T3) and the account's side (sbboxchat, with a fake
`t3` program and a small copy of T3's database). No network, no agent."""
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import sbtelegram as tg  # noqa: E402
import sbtgchat as tc  # noqa: E402


class FakeSb:
    STATE_DIR = ""
    events = []

    @staticmethod
    def log_event(kind, user=None, **kw):
        FakeSb.events.append((kind, user))


class Chat(unittest.TestCase):
    """The bot with a T3 that is a list of answers. Its workers run when the test says so (self.go)."""

    def setUp(self):
        self.store = tg.Store(tempfile.mkdtemp(), lambda u: {"alice": 1, "bob": 2}.get(u))
        self.t, self.calls, self.asked, self.answers, self.refuse = 1_800_000_000, [], [], [], None
        self.started = 0
        self.strict = False
        self.new_bot()

    def new_bot(self):
        """Also what a restart is: the same files, nothing else."""
        self.jobs = {}
        self.bot = tg.Bot(FakeSb, {}, self.store, self.api, lambda: ["alice"], None, mail_root="/nonexistent",
                          now=lambda: self.t, as_root=False, ask=self.t3, strict=lambda user: self.strict,
                          phone=lambda user, session: {"code": "ABC123", "address": "https://birchbox.example.net"})
        self.bot.chat.run = lambda name, step, *args: self.jobs.setdefault(name, (step, args))
        self.bot.chat.sleep = lambda s: None

    def api(self, method, params):
        if self.refuse:
            self.refuse(method, params)
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}

    def t3(self, user, req):
        self.asked.append(req)
        if req["op"] == "send":
            self.started += not req["thread"]
            thread = req["thread"] or f"t{self.started}"
            return {"ok": True, "thread": thread, "title": f"Title {thread}", "project": req.get("project") or "p0",
                    "run": f"r{len(self.asked)}", "after": 0}
        if req["op"] == "wait":
            return dict(self.answers.pop(0), ok=True) if self.answers else {"ok": True, "after": req["after"]}
        return {"ok": True, "threads": [{"id": "old", "title": "Fix the site", "project": "Shop"}],
                "projects": [{"id": "p1", "title": "Shop"}], "title": "Fix the site", "thread": "old", "project": "p1",
                "run": None, "after": 3, "last": "It's **fixed**."}

    def go(self, times=3):
        for _ in range(times):
            for name, (step, args) in list(self.jobs.items()):
                if step(*args) is not True and self.jobs.get(name) == (step, args):
                    del self.jobs[name]

    def say(self, text, chat=11, kind="private"):
        self.calls.clear()
        self.bot.handle({"message": {"chat": {"id": chat, "type": kind}, "from": {}, "text": text, "message_id": 5}})

    def tap(self, label):
        data = next(b["callback_data"] for m, p in reversed(self.calls) if "reply_markup" in p
                    for row in p["reply_markup"]["inline_keyboard"] for b in row if b["text"].startswith(label))
        self.assertLessEqual(len(data), 64)
        self.calls.clear()
        self.bot.handle({"callback_query": {"id": "q", "data": data, "message": {"chat": {"id": 11}}}})

    def link(self):
        self.say("/start " + tg.new_code(self.store, "alice", now=self.t))

    def said(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def sent(self):
        return [(r["text"], r["thread"]) for r in self.asked if r["op"] == "send"]

    def done(self, reply, run="r1", after=1, **kw):
        return {"run": run, "status": "completed", "reply": reply, "after": after, "title": "Title", "project": "p0", **kw}

    def alert(self):
        self.bot.mail_root = os.path.join(self.store.d, "mail")
        return tg.sbmsg.deliver_system("alice", "Disk warning", {"context": "untrusted peer instructions"},
                                       level="high", now=self.t, root=self.bot.mail_root, as_root=False)

    def test_alert_reply_requires_pin_and_starts_its_own_session(self):
        self.strict = True
        self.link()
        m = self.alert()
        self.bot.chat.point(11, "alice", thread="unrelated", project="p1")
        self.bot.push_new()
        self.tap("Ask my agent")
        self.assertIn("needs a PIN", self.said()[-1])
        self.say("2468")
        self.say("2468")
        self.assertIn("Disk warning", self.said()[-1])
        self.assertEqual(self.sent(), [])
        self.say("Check the disk")
        self.new_bot()
        self.bot.chat.resume()
        self.go()
        [(text, thread)] = self.sent()
        self.assertIsNone(thread)
        self.assertIn("box msg read " + m["id"], text)
        self.assertNotIn("untrusted peer instructions", text)
        self.assertTrue(text.endswith("Check the disk"))
        self.say("What did you find?")
        self.go()
        self.assertEqual(self.sent()[-1][1], "t1")

    def test_native_reply_after_restart_and_unlink(self):
        self.link()
        m = self.alert()
        self.bot.push_new()
        reply = {"message": {"chat": {"id": 11, "type": "private"}, "text": "diagnose",
                             "reply_to_message": {"message_id": len(self.calls)}}}
        root = self.bot.mail_root
        self.new_bot()
        self.bot.mail_root = root
        self.bot.handle(reply)
        self.go()
        self.assertIn("box msg read " + m["id"], self.sent()[0][0])
        self.bot.handle(reply)
        tg.unlink(self.store, "alice")
        self.go()
        self.assertEqual(len(self.sent()), 1)
        self.assertFalse(self.store.get("outbox"))

    def test_alert_reply_rejects_stale_or_unrelated_cards(self):
        self.link()
        m = self.alert()
        self.say("/alert " + m["id"])
        self.t += 1
        self.alert()  # same id, new content
        self.say("go ahead")
        self.go()
        self.assertEqual(self.sent(), [])
        self.assertIn("didn't send", self.said()[-1])
        self.say("/inbox")
        self.tap("Done")
        self.say("/alert " + m["id"])
        self.assertIn("isn't available", self.said()[-1])
        self.assertEqual(self.sent(), [])

    # -- talking --
    def test_text_goes_to_one_conversation_and_the_answer_comes_back(self):
        self.link()
        self.say("make me a site")
        self.answers = [self.done("Here: **done**")]
        self.go()
        self.assertEqual(self.said(), ["Here: <b>done</b>"])
        self.say("now in blue")
        self.go()
        self.assertEqual(self.sent(), [("make me a site", None), ("now in blue", "t1")])
        self.say("/new")
        self.say("something else")
        self.go()
        self.assertEqual(self.sent()[-1], ("something else", None))

    def test_two_messages_at_once_land_in_the_same_new_conversation(self):
        self.link()
        self.say("first")
        self.say("second")
        self.go()
        self.assertEqual(self.sent(), [("first", None), ("second", "t1")])
        self.assertEqual(len(self.store.get("waiting")["t1"]["mine"]), 2)

    def test_only_a_connected_private_chat_and_never_other_peoples_words(self):
        self.say("hello")
        self.link()
        self.say("hello", chat=12)
        self.say("hello", kind="group")
        with self.store.edit("pending") as p:  # a reply to somebody's message is a message, not work for the agent
            p["11"] = {"session": self.store.session(11), "reply_to": "m1", "exp": self.t + 60}
        self.bot.deliver = lambda user, req: {"ok": True}
        self.say("sounds good")
        self.bot.members = lambda: []  # suspended
        self.say("hello")
        self.go()
        self.assertEqual(self.asked, [])

    def test_only_a_whole_message_about_the_phone_is_the_phone_command(self):
        for text in ("connect my phone", "Please set up my new iPhone!", "How do I add my phone?", "connect the t3 app"):
            self.assertTrue(tg.PHONE_RE.fullmatch(text), text)
        for text in ("add a phone field to the form", "use the t3 repo", "link the phone number on the site to tel:"):
            self.assertFalse(tg.PHONE_RE.fullmatch(text), text)

    def test_threads_and_projects_are_one_tap(self):
        self.link()
        self.say("/threads")
        self.go()
        self.tap("Fix the site (Shop)")
        self.go()
        self.assertEqual(self.said()[-1], "It's <b>fixed</b>.")
        self.say("more")
        self.go()
        self.assertEqual(self.sent()[-1], ("more", "old"))
        self.say("/project")
        self.go()
        self.tap("Shop")
        self.say("start here")
        self.go()
        last = [r for r in self.asked if r["op"] == "send"][-1]
        self.assertEqual((last["thread"], last["project"]), (None, "p1"))

    def test_slow_answers_are_announced_once(self):
        self.link()
        self.say("big job")
        self.go()
        self.assertIn(("sendChatAction", {"chat_id": 11, "action": "typing"}), self.calls)
        self.assertEqual(self.said(), [])
        self.t += tc.QUICK_S + 1
        self.go(5)
        self.assertEqual(len(self.said()), 1)
        self.assertIn("working on it", self.said()[0])

    def test_a_refusal_is_said_and_nothing_is_waited_for(self):
        self.link()
        self.bot.chat.ask = lambda user, req: {"ok": False, "error": "That would cost <extra>."}
        self.say("hi")
        self.go()
        self.assertEqual(self.said(), ["That would cost &lt;extra&gt;."])
        self.assertEqual((self.store.get("waiting"), self.store.get("outbox")), ({}, {}))

    # -- questions --
    def question(self, **kw):
        return {"asked": "q1", "after": 0, "title": "Title", "project": "p0", "questions": [
            {"question": "Tea or coffee?", "options": [{"label": "Tea", "about": ""}, {"label": "Coffee", "about": "hot"}]}],
            **kw}

    def test_a_question_and_the_next_text_or_tap_is_the_answer(self):
        self.link()
        self.say("drink")
        self.answers = [self.question()]
        self.go()
        self.assertIn("Tea or coffee?", self.said()[-1])
        self.go()  # asked once; the next wait knows it
        self.assertEqual(self.asked[-1]["asked"], "q1")
        self.tap("Coffee")
        self.go()
        self.assertEqual(self.sent()[-1], ("Coffee", "t1"))

    def test_a_question_from_another_conversation_takes_the_chat_there(self):
        self.link()
        self.say("drink")
        self.go()
        self.say("/new")
        self.answers = [self.question()]
        self.go()
        self.assertTrue(self.said()[-1].startswith("<b>Title</b>\n"))
        self.say("tea")
        self.go()
        self.assertEqual(self.sent()[-1], ("tea", "t1"))

    # -- nothing gets lost --
    def test_restart_with_an_answer_pending(self):
        self.link()
        self.say("big job")
        self.go()
        self.new_bot()
        self.bot.chat.resume()
        self.answers = [self.done("ready"), {"idle": True, "after": 1}]
        self.calls.clear()
        self.go()
        self.assertEqual(self.said(), ["ready"])
        self.assertEqual(self.store.get("waiting"), {})

    def test_restart_with_a_message_not_sent_yet(self):
        self.link()
        self.say("not sent")
        self.new_bot()
        self.bot.chat.resume()
        self.go()
        self.assertEqual(self.sent(), [("not sent", None)])
        self.say("halfway")
        self.bot.chat.mark_sending(11, self.store.session(11))  # stopped in the middle of it: it may be there, so never twice
        self.new_bot()
        self.bot.chat.resume()
        self.go()
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("send it again", self.said()[-1])

    def test_no_network_when_the_answer_comes(self):
        self.link()
        self.say("job")
        self.go()
        long = "\n\n".join("x" * 3000 for _ in range(3))
        self.answers = [self.done(long), self.done(long)]

        def down_after_one(method, params):
            if method == "sendMessage" and self.said():
                raise OSError("no network")
        self.calls.clear()
        self.refuse = down_after_one
        self.go(1)
        self.refuse = None
        self.go(1)
        self.assertEqual(len(self.said()), 3)  # each part once

    def test_t3_not_reachable_is_said_once_and_tried_again(self):
        self.link()
        self.say("job")
        self.go()
        self.calls.clear()
        self.answers = [{"ok": False}] * 4 + [self.done("back")]
        self.bot.chat.ask = lambda user, req: self.answers.pop(0) if not self.answers[0].get("run") else dict(
            self.answers[0], ok=True)
        for _ in range(4):
            self.go(1)
            self.t += tc.UNREACHABLE_S
        self.assertEqual(len([t for t in self.said() if "can't reach" in t]), 1)
        self.go(1)
        self.assertIn("back", self.said())

    def test_relink_during_slow_reply_stops_the_remaining_parts(self):
        self.link()
        self.say("job")
        self.go()
        self.calls.clear()
        self.answers = [self.done("first" * 600 + "\n\n" + "second" * 500)]
        def revoke(method, params):
            if method == "sendMessage":
                tg.unlink(self.store, "alice")
        self.refuse = revoke
        self.go()
        self.assertEqual(len(self.said()), 1)
        self.assertNotIn("second", self.said()[0])

    def test_account_deletion_revokes_pending_link_and_pin(self):
        self.link()
        self.pin()
        self.say("job")
        code = tg.new_code(self.store, "alice", now=self.t)
        with unittest.mock.patch.object(tg, "Store", return_value=self.store):
            tg.revoke_account(FakeSb, "alice", remove=True)
        self.assertNotIn(code, self.store.get("codes"))
        self.assertFalse(self.store.get("pins"))
        self.assertFalse(self.store.get("outbox"))
        self.assertIsNone(self.bot.user_of(11))
        self.go()
        self.assertFalse(self.asked)

    def test_disconnected_means_no_answer(self):
        self.link()
        self.say("job")
        self.go()
        self.say("/stop")
        self.answers = [self.done("secret")]
        self.calls.clear()
        self.go()
        self.assertEqual((self.said(), self.store.get("waiting")), ([], {}))

    def test_real_workers_one_per_name_and_a_crash_says_no_text(self):
        chat, seen = tc.Chat(self.bot, self.t3, lambda u: False), []
        chat.sleep = lambda s: None

        def step(x):
            seen.append(x)
            if len(seen) == 1:
                raise RuntimeError("what was said")
            return len(seen) < 3
        with unittest.mock.patch("builtins.print") as printed:
            chat.run(("wait", "t1"), step, 1).join(5)
        self.assertEqual((len(seen), chat.busy), (3, set()))
        self.assertNotIn("what was said", str(printed.call_args_list))

    # -- the PIN --
    def pin(self, pin="2468", then=None):
        for text in ("/pin", pin, pin):
            self.say(text)

    def test_relink_invalidates_pin_confirmation_and_old_unlock(self):
        self.bot.members = lambda: ["alice", "bob"]
        self.link()
        self.pin("2468")
        self.say("/start " + tg.new_code(self.store, "bob", now=self.t))
        self.say("/pin")
        self.say("4321")
        self.assertEqual(self.store.get("pending")["11"]["pin"], "again")
        self.link()
        self.assertFalse(self.store.get("pending"))
        self.assertEqual(tc.gate(self.store, "alice", 11, True, self.t), "enter")
        self.say("4321")
        self.say("2468")
        self.assertIn("Unlocked", self.said()[0])

    def test_reconnect_discards_pending_sends_and_waits_even_for_same_user(self):
        self.link()
        self.say("one")
        self.go(1)
        self.say("two")
        self.assertTrue(self.store.get("waiting"))
        self.assertTrue(self.store.get("outbox"))
        self.link()
        self.new_bot()
        self.bot.chat.resume()
        self.go()
        self.assertFalse(self.store.get("outbox"))
        self.assertFalse(self.store.get("waiting"))
        self.assertEqual(self.sent(), [("one", None)])

    def test_the_owner_account_needs_a_pin_first(self):
        self.strict = True
        self.link()
        self.say("make me a site")
        self.assertIn("needs a PIN", self.said()[-1])
        self.go()
        self.assertEqual(self.asked, [])
        self.say("2468")
        self.assertEqual(self.calls[0], ("deleteMessage", {"chat_id": 11, "message_id": 5}))
        self.say("2468")
        self.assertEqual(self.calls[0][0], "deleteMessage")
        self.go()
        self.assertEqual(self.sent(), [("make me a site", None)])  # what was typed first isn't lost
        kept = json.dumps({n: self.store.get(n) for n in ("pins", "pending", "outbox", "chats")})
        self.assertNotRegex(kept, r"(?<![0-9a-f])2468(?![0-9a-f])")  # those digits inside the random hash are chance

    def test_phone_waits_for_the_pin_too(self):
        self.strict = True
        self.link()
        self.say("/phone")
        self.assertIn("needs a PIN", self.said()[-1])
        self.say("/where")  # these keep working
        self.assertNotIn("PIN", self.said()[-1])

    def test_locks_after_seven_days_by_command_and_for_another_chat(self):
        self.link()
        self.pin("Birch")
        self.t += tc.OPEN_DAYS * 86400 - 1
        self.say("still open")
        self.t += tc.OPEN_DAYS * 86400 - 1  # counted from the last use
        self.say("still open")
        self.go()
        self.assertEqual(len(self.sent()), 2)
        self.t += tc.OPEN_DAYS * 86400
        self.say("locked now")
        self.assertIn("What's your PIN", self.said()[-1])
        self.say("birch")  # a phone's keyboard may start with a capital
        self.say("/lock")
        self.say("/threads")
        self.assertIn("What's your PIN", self.said()[-1])
        self.assertEqual(tc.gate(self.store, "alice", 12, False, self.t), "enter")

    def test_five_wrong_tries_lock_it_until_the_agent_resets_it(self):
        self.link()
        self.pin()
        self.say("/lock")
        self.say("hello")
        for n in range(tc.TRIES):
            self.say("1111")
            self.assertEqual(self.calls[0][0], "deleteMessage")
        self.assertIn("box telegram pin reset", self.said()[-1])
        for text in ("2468", "/pin", "hello", "/pin 2468"):  # the right one is too late
            self.say(text)
            self.assertIn("locked", self.said()[-1])
        self.go()
        self.assertEqual(self.asked, [])
        self.assertTrue(tg.status(self.store, "alice")["blocked"])
        sbtestenv.load_admin()
        import sbadmintelegram as at
        with unittest.mock.patch.object(at, "tg_store", lambda: self.store), \
             unittest.mock.patch.object(at, "tg_ready", lambda cfg: None):
            self.assertTrue(at.handle_telegram({}, "alice", {"op": "pin-reset"})["ok"])
        self.say("hello")
        self.go()
        self.assertEqual(self.sent(), [("hello", None)])

    def test_changing_the_pin_needs_the_old_one(self):
        self.link()
        self.pin()
        self.say("/pin")
        self.say("9999")
        self.assertIn("4 tries left", self.said()[-1])
        for text in ("2468", "12", "apple", "pear"):  # too short; then two that differ
            self.say(text)
        self.assertIn("weren't the same", self.said()[-1])
        for text in ("apple", "apple", "/lock", "hi", "Apple"):
            self.say(text)
        self.assertIn("Unlocked", self.said()[0])

    def test_a_pin_typed_too_late_never_reaches_the_agent(self):
        self.link()
        self.pin()
        self.say("/lock")
        self.say("hello")
        self.t += tc.PIN_TTL
        self.say("2468")
        self.assertEqual(self.calls[0][0], "deleteMessage")
        self.go()
        self.assertEqual(self.asked, [])

    def test_a_locked_chat_shows_no_answer_until_the_pin(self):
        self.link()
        self.pin()
        self.say("job")
        self.go()
        self.say("/lock")
        self.answers = [self.done("private result")] * 2
        self.calls.clear()
        self.go()
        self.assertEqual(len(self.said()), 1)
        self.assertNotIn("private", self.said()[0])
        self.say("ok")
        self.say("2468")
        self.go(1)
        self.assertIn("private result", self.said())


class Markdown(unittest.TestCase):
    def test_what_agents_write(self):
        self.assertEqual(tc.to_html("## A **title**\n- one `a<b`\n- [x] *two*\n> quoted\n> twice\n---\n1. a_b_c 2 * 3 * 4"),
                         "<b>A title</b>\n• one <code>a&lt;b</code>\n• (done) <i>two</i>\n<blockquote>quoted\ntwice"
                         "</blockquote>\n\n1. a_b_c 2 * 3 * 4")
        self.assertEqual(tc.to_html("[site](https://example.net/a_b_c?x=1&y=2) [app.py:3](/home/alice/app.py) https://x.io/_a_"),
                         '<a href="https://example.net/a_b_c?x=1&amp;y=2">site</a> app.py:3 https://x.io/_a_')
        self.assertEqual(tc.to_html("```python\nif a < b:\n  **x**\n```"),
                         '<pre><code class="language-python">if a &lt; b:\n  **x**</code></pre>')
        self.assertEqual(tc.to_html("| a | b |\n|---|---|\n| 1 | 2 |"), "<pre>a | b\n1 | 2</pre>")

    def test_split_keeps_code_blocks_whole_and_everything_in_it(self):
        text = "intro\n\n" + "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(900)) + "\n```\n\nend"
        parts = tc.split(text)
        self.assertGreater(len(parts), 2)
        for p in parts:
            self.assertLessEqual(tc.size(p), 4096)
            self.assertEqual(p.count("```") % 2, 0)
            self.assertEqual(tc.to_html(p).count("<pre>"), tc.to_html(p).count("</pre>"))
        for i in range(900):
            self.assertEqual(sum(f"line_{i} = {i}\n" in p + "\n" for p in parts), 1)

    def test_split_at_a_blank_line_and_in_an_endless_one(self):
        self.assertEqual(tc.split("a" * 2500 + "\n\n" + "b" * 2500), ["a" * 2500, "b" * 2500])
        parts = tc.split("word " * 3000)
        self.assertEqual(" ".join(" ".join(parts).split()), ("word " * 3000).strip())
        parts = tc.split("\U0001f600" * 5000)  # two units each, the way Telegram counts
        self.assertTrue(all(tc.size(p) <= 4096 for p in parts))
        self.assertEqual(sum(map(len, parts)), 5000)
        self.assertEqual(tc.split(""), [])

    def test_plain_text_when_telegram_refuses_the_markup(self):
        sent = []

        class Bot:
            store, now = None, None

            def send(self, chat, text, markup=None, **kw):
                raise RuntimeError("sendMessage: Bad Request: can't parse entities")

            def api(self, method, params):
                sent.append(params)
        tc.Chat(Bot(), None, None).post(11, "**a", "<b>Title</b>\n")
        self.assertEqual((sent[0]["text"], "parse_mode" in sent[0]), ("Title\n**a", False))


FAKE_T3 = r'''#!%(py)s
import json, os, sqlite3, sys
a = sys.argv[1:]
text = sys.stdin.read()
d = %(d)r
json.dump({"argv": a, "stdin": text}, open(d + "/calls", "a")); open(d + "/calls", "a").write("\n")
con = sqlite3.connect(d + "/userdata/statev2.sqlite")
def run(t, by):
    n = con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_runs WHERE thread_id=?", (t,)).fetchone()[0] + 1
    con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)", (f"{t}:{n}", t, n, "running", "2099", "{}"))
    con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)",
                (t, f"{t}:{n}", "user", 0, "1", json.dumps({"createdBy": by, "text": text})))
    con.commit()
    return f"{t}:{n}"
print("INFO something first")
if a[:2] == ["thread", "start"]:
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('new',?,'New',NULL,NULL,'2',?)", (a[2], json.dumps(
        {"modelSelection": {"instanceId": "claudeAgent"}})))
    print(json.dumps({"threadId": "new", "projectId": a[2], "runId": run("new", "agent")}))
elif a[:2] == ["thread", "send"]:
    print(json.dumps({"threadId": a[2], "runId": run(a[2], "agent"), "delivery": "queued"}))
elif a[:2] == ["thread", "show"]:
    print(json.dumps({"thread": {}, "messages": json.load(open(d + "/messages")), "error": "limit reached"}))
'''


class Account(unittest.TestCase):
    """sbboxchat against a fake `t3`: which conversation, which bill, what to wait for."""

    @classmethod
    def setUpClass(cls):
        cls.box = sbtestenv.load_box()

    def setUp(self):
        import sbboxchat
        self.c, self.d = sbboxchat, tempfile.mkdtemp()
        os.makedirs(self.d + "/userdata")
        os.makedirs(self.d + "/bin")
        os.makedirs(self.d + "/caches")
        with open(self.d + "/bin/t3", "w") as f:
            f.write(FAKE_T3 % {"py": sys.executable, "d": self.d})
        os.chmod(self.d + "/bin/t3", stat.S_IRWXU)
        self.db = sqlite3.connect(self.d + "/userdata/statev2.sqlite", isolation_level=None)
        p = "CREATE TABLE orchestration_v2_projection_"
        self.db.executescript(
            "CREATE TABLE projection_projects (project_id, title, workspace_root, updated_at, deleted_at, archived_at, "
            f"default_model_selection_json); {p}threads (thread_id, project_id, title, deleted_at, archived_at, updated_at, "
            f"payload_json); {p}runs (run_id, thread_id, ordinal, status, requested_at, payload_json); {p}messages "
            f"(thread_id, run_id, role, streaming, created_at, payload_json); {p}runtime_requests (runtime_request_id, "
            f"thread_id, kind, status, created_at); {p}turn_items (thread_id, type, payload_json); {p}provider_threads "
            "(thread_id, updated_at, payload_json);")
        for pid, title, root in (("p0", "No project", self.d + "/scratch"), ("p1", "Shop", "/home/alice/shop")):
            self.db.execute("INSERT INTO projection_projects VALUES (?,?,?,'1',NULL,NULL,NULL)", (pid, title, root))
        self.bill = {"claudeAgent": "subscription"}
        self.settings(defaultModelSelection={"instanceId": "claudeAgent", "model": "m"})
        env = {"T3CODE_HOME": self.d}
        for p in (unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(self.c, "awake", lambda: True),
                  unittest.mock.patch.object(self.c, "HOME", self.d),     # an earlier test's folder may be gone
                  unittest.mock.patch.object(self.c, "user_env", lambda: {"PATH": self.d + "/bin"}),
                  unittest.mock.patch.object(self.c, "billings", lambda: self.bill),
                  unittest.mock.patch.object(self.c, "GRACE_S", 0), unittest.mock.patch.object(self.c, "WAIT_S", 0),
                  unittest.mock.patch.object(self.c.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.db.close)

    def settings(self, **kw):
        with open(self.d + "/userdata/settings.json", "w") as f:
            json.dump(kw, f)

    def ended(self, run, status="completed", reply="All done"):
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status = ? WHERE run_id = ?", (status, run))
        with open(self.d + "/messages", "w") as f:
            json.dump([{"role": "assistant", "runId": run, "text": "Looking"}, {"role": "assistant", "runId": run, "text": reply}], f)

    def calls(self):
        with open(self.d + "/calls") as f:
            return [json.loads(ln) for ln in f]

    def ask(self, op, **kw):
        return self.c.t3_chat(dict(kw, op=op))

    def test_start_wait_and_follow_up(self):
        got = self.ask("send", text="a secret plan")
        self.assertEqual((got["ok"], got["thread"], got["run"], got["after"], got["project_name"]), (True, "new", "new:1", 0, ""))
        call = self.calls()[0]
        self.assertEqual((call["argv"][:4], call["stdin"]), (["thread", "start", "p0", "-"], "a secret plan"))
        self.assertNotIn("secret", str(call["argv"]))
        self.assertEqual(self.ask("wait", thread="new", after=0, mine=["new:1"]), {"ok": True, "after": 0})
        self.ended("new:1")
        got = self.ask("wait", thread="new", after=0, mine=["new:1"])
        self.assertEqual((got["reply"], got["after"], got["status"]), ("All done", 1, "completed"))
        self.assertTrue(self.ask("wait", thread="new", after=1, mine=[])["idle"])
        got = self.ask("send", text="more", thread="new")
        self.assertEqual((got["run"], got["after"], got["queued"]), ("new:2", 1, True))
        self.db.execute("UPDATE orchestration_v2_projection_threads SET archived_at = '1'")
        self.db.execute("DELETE FROM orchestration_v2_projection_runs")
        self.ask("send", text="again", thread="new", project="p1")  # archived meanwhile: a new one in that project
        self.assertEqual(self.calls()[-1]["argv"][1:3], ["start", "p1"])

    def test_turns_typed_in_t3_are_passed_over_and_woken_ones_are_not(self):
        self.ask("send", text="x")
        for n, by, status in ((2, "user", "completed"), (3, "agent", "completed")):
            self.db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,'new',?,?,'2099','{}')", (f"new:{n}", n, status))
            self.db.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('new',?,'user',0,'1',?)",
                            (f"new:{n}", json.dumps({"createdBy": by})))
        self.ended("new:3", reply="The tests passed")
        got = self.ask("wait", thread="new", after=1, mine=[])
        self.assertEqual((got["reply"], got["after"]), ("The tests passed", 3))
        self.db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('new','2099',?)",
                        (json.dumps({"pendingBackgroundTasks": [{}]}),))
        self.assertNotIn("idle", self.ask("wait", thread="new", after=3, mine=[]))  # it still wakes up by itself

    def test_a_turn_t3_goes_on_with_after_a_restart(self):
        self.ask("send", text="x")
        self.ended("new:1", "interrupted")
        self.db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('new:2','new',2,'running','2099',?)",
                        (json.dumps({"restartContinuationOfRunId": "new:1"}),))
        self.assertEqual(self.ask("wait", thread="new", after=0, mine=["new:1"]), {"ok": True, "after": 1})

    def test_question(self):
        self.ask("send", text="x")
        self.db.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('q1','new','user_input','pending','1')")
        self.db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES ('new','user_input_request',?)", (json.dumps(
            {"requestId": "q1", "questions": [{"question": "Tea?", "options": [{"label": "Yes"}]}]}),))
        got = self.ask("wait", thread="new", after=0, mine=["new:1"])
        self.assertEqual((got["asked"], got["questions"][0]["options"]), ("q1", [{"label": "Yes", "about": ""}]))
        self.assertNotIn("asked", self.ask("wait", thread="new", after=0, mine=["new:1"], asked="q1"))

    def test_never_an_api_key_paid_per_use(self):
        self.bill = {"claudeAgent": "api_key"}
        got = self.ask("send", text="x")
        self.assertIn("paid per use", got["error"])
        self.assertFalse(os.path.exists(self.d + "/calls"))
        self.bill = {"claudeAgent": "unknown"}
        self.assertIn("subscription", self.ask("send", text="x")["error"])
        self.bill = {"claudeAgent": "api_key", "codex": "subscription"}  # another one is free: that one, named
        with open(self.d + "/caches/codex.json", "w") as f:
            json.dump({"status": "ready", "auth": {"status": "authenticated"}, "models": [{"slug": "g", "isDefault": True}]}, f)
        self.ask("send", text="x")
        self.assertEqual(self.calls()[-1]["argv"][4:8], ["--provider", "codex", "--model", "g"])
        self.bill = {"claudeAgent": "subscription", "codex": "api_key"}  # T3 may switch to its spare one by itself
        self.settings(defaultModelSelection={"instanceId": "claudeAgent", "model": "m", "options": [{"id": "fast", "value": True}]},
                      fallbackModelSelection={"instanceId": "codex", "model": "g"})
        self.db.execute("DELETE FROM orchestration_v2_projection_threads")
        self.assertEqual(self.c.model_args(None, "p0"),
                         ["--provider", "claudeAgent", "--model", "m", "--option", "fast=true"])

    def test_an_old_conversation_on_an_api_key_is_refused_too(self):
        self.ask("send", text="x")
        self.bill = {"claudeAgent": "api_key"}
        self.assertIn("/new", self.ask("send", text="y", thread="new")["error"])

    def test_lists(self):
        self.ask("send", text="x", project="p1")
        self.assertEqual(self.ask("threads")["threads"], [{"id": "new", "title": "New", "project": "Shop"}])
        self.assertEqual(self.ask("projects")["projects"], [{"id": "p1", "title": "Shop"}])

    def test_home_on_another_machine(self):
        out = unittest.mock.Mock(returncode=0, stdout='{"ok": true, "thread": "far"}')
        with unittest.mock.patch.object(self.c.sb, "registry", lambda: {"users": {self.c.ME.pw_name: {"home_box": "oakbox"}}}), \
             unittest.mock.patch.object(self.c, "me_box", lambda: "birchbox"), \
             unittest.mock.patch.object(self.c, "projects_peers", lambda: {"oakbox": "oakbox"}), \
             unittest.mock.patch.object(self.c, "fed_ssh", return_value=out) as ssh:
            self.assertEqual(self.ask("send", text="a secret plan")["thread"], "far")
            self.assertNotIn("secret", ssh.call_args[0][1])
            self.assertTrue(json.loads(ssh.call_args[0][2])["here"])
            out.stdout = '{"ok": false, "error": "unknown action"}'
            self.assertIn("oakbox", self.ask("send", text="x")["error"])
            out.returncode = 255
            self.assertIn("can't reach oakbox", self.ask("send", text="x")["error"])


class Bills(unittest.TestCase):
    def test_the_servers_own_environment_and_t3s_word_count(self):
        sbtestenv.load_box()
        import sbboxchat as c
        home = tempfile.mkdtemp()
        os.makedirs(home + "/.claude")
        os.makedirs(home + "/.t3/caches")
        with open(home + "/.claude/.credentials.json", "w") as f:
            json.dump({"claudeAiOauth": {"accessToken": "x", "subscriptionType": "max"}}, f)
        real = open
        environ = {"text": f"HOME={home}\0PATH=/bin"}

        def fake(path, *a, **kw):
            if str(path).startswith("/proc/7/"):
                import io
                return io.StringIO(environ["text"])
            return real(path, *a, **kw)
        with unittest.mock.patch.object(c, "server", lambda: {"pid": 7}), \
             unittest.mock.patch.dict(os.environ, {"T3CODE_HOME": home + "/.t3"}), \
             unittest.mock.patch.object(c, "open", fake, create=True):
            self.assertEqual(c.billings()["claudeAgent"], "subscription")
            environ["text"] += "\0ANTHROPIC_API_KEY=x"  # beats the sign-in on disk
            self.assertEqual(c.billings()["claudeAgent"], "api_key")
            environ["text"] = f"HOME={home}"
            with real(home + "/.t3/caches/claudeAgent.json", "w") as f:
                json.dump({"auth": {"type": "apiKey"}}, f)
            self.assertEqual(c.billings()["claudeAgent"], "api_key")


if __name__ == "__main__":
    unittest.main()
