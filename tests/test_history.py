"""The History tab and `box me chats|prompts|show` (lib/sbhistory.py, lib/sbwebhistory.py) on made-up chats. Stdlib only,
no root, no network:
    python3 -m unittest tests.test_history -v"""

import importlib.machinery
import importlib.util
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import history_data  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbhistory as h  # noqa: E402
import sbme  # noqa: E402
import sbwebhistory as wh  # noqa: E402
import sbwebcore  # noqa: E402
import sbwebpages  # noqa: E402

NOW = int(time.time())
admin = sbtestenv.load_admin()
_loader = importlib.machinery.SourceFileLoader("history_web", os.path.join(sbtestenv.LIB, "sharedbox-web"))
web = importlib.util.module_from_spec(importlib.util.spec_from_loader("history_web", _loader))
_loader.exec_module(web)


class History(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = cls.tmp.name
        history_data.make(cls.home, NOW)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def titles(self, **kw):
        return [c["title"] or c["first"] for c in h.find_chats(self.home, **kw)["items"]]

    def test_only_the_persons_own_chats_newest_first_and_once(self):
        self.assertEqual(self.titles(), ["Fix photo upload", "Make the blog load faster", "Plan the shop page", "Long talk"])
        every = self.titles(everyone=True)
        self.assertIn("Review the upload fix", every)
        self.assertIn("reply ok", every)
        self.assertEqual(every.count("Fix photo upload"), 1)  # T3's copy of the same chat isn't a second one

    def test_the_transcript_gets_the_threads_link(self):
        c = h.find_chats(self.home)["items"][0]
        self.assertEqual((c["id"], c["link"]), (history_data.CHAT, "t3-thread://v2/" + history_data.THREAD))

    def test_a_t3_that_moved_here_from_another_machine(self):
        """Its threads are saved under this machine, its sessions under the old one; the website opens one T3 only."""
        old, own = "99999999-2222-3333-4444-555555555555", history_data.ENV
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as second:
            history_data.make(home, NOW)
            con = sbme.connect(sbme.db_path(home))
            sid = "oakbox:codex:c0000000-0000-0000-0000-000000000002"
            with con:
                con.execute("INSERT INTO t3_threads(box,thread_id,provider,native_id,sid,title,link) VALUES('treebox','moved-1',"
                            "'codex','c0000000-0000-0000-0000-000000000002',?,'Blog',?)", (sid, f"t3-thread://v2/{old}/moved-1"))
            con.close()
            for folder, env in ((home, own), (second, old)):
                os.makedirs(os.path.join(folder, ".t3", "userdata"))
                with open(os.path.join(folder, ".t3", "userdata", "environment-id"), "w") as f:
                    f.write(env + "\n")
            me = SimpleNamespace(pw_uid=os.getuid(), pw_name="ada")
            cfg = dict(sb.DEFAULTS, OWNER_T3_PORT="3773", OWNER_SITE_T3=f"3775 {second}")

            def linked(cfg_, owner):
                with mock.patch.object(sb, "owner_account", return_value=owner):
                    env = h.site_env(home, cfg_)
                return [bool(h.answer(home, {"op": "chat", "id": i}, env)["chat"]["link"]) for i in (sid, history_data.CHAT)]
            self.assertEqual(linked(cfg, me), [True, False])                              # the site opens the T3 that moved
            self.assertEqual(linked(dict(cfg, OWNER_SITE_T3=""), me), [False, True])      # it opens this machine's own
            self.assertEqual(linked(cfg, SimpleNamespace(pw_uid=-1)), [False, True])      # a friend: always their own
            os.unlink(os.path.join(second, ".t3", "userdata", "environment-id"))
            self.assertEqual(linked(cfg, me), [False, False])

    def test_search(self):
        r = h.find_chats(self.home, "upload")
        self.assertEqual([c["title"] for c in r["items"]], ["Fix photo upload"])
        self.assertIn("\x02upload\x03", r["items"][0]["snippet"])
        self.assertEqual(self.titles(words="long talk"), ["Long talk"])  # by its title alone
        self.assertEqual(self.titles(words="half ti"), ["Make the blog load faster"])  # the last word half typed
        self.assertEqual(self.titles(words="probably fails"), [])  # the agents' reasoning isn't searched
        self.assertEqual(self.titles(when="week"), ["Fix photo upload", "Make the blog load faster"])
        self.assertEqual(self.titles(proj="blog"), ["Make the blog load faster"])

    def test_any_search_text_is_safe(self):
        for words in ('"', "a AND", "NEAR(", "x* OR -y", "text:foo", "'; DROP", "()", "\x00", "   ", '"two words" thr'):
            self.assertTrue(h.find_chats(self.home, words)["ok"], words)
            self.assertTrue(h.find_prompts(self.home, words)["ok"], words)

    def test_prompts(self):
        r = h.find_prompts(self.home)
        self.assertEqual(r["total"], 2 + 1 + 2 + 45)
        self.assertEqual(r["items"][0]["text"], "Great, now do the same for Profile pictures")
        self.assertTrue(r["more"])
        self.assertEqual(len(h.find_prompts(self.home, page=2)["items"]), 20)
        self.assertEqual([p["text"] for p in h.find_prompts(self.home, "faster")["items"]], ["Make the blog load faster"])

    def test_read_chat(self):
        r = h.read_chat(self.home, history_data.CHAT, words="stored")
        first = r["turns"][0]
        self.assertEqual((first["steps"], first["found_in_work"], r["found"]), (2, True, [1]))
        self.assertEqual([("note" in x, x.get("bad")) for x in first["work"]], [(True, None), (False, False), (False, True)])
        self.assertTrue(first["answer"].startswith("**Fixed.**"))
        self.assertEqual(h.read_chat(self.home, "c0000000-0000-0000-0000-000000000004")["pages"], 3)
        r = h.read_chat(self.home, "c0000000-0000-0000-0000-000000000004", at=61)  # question 31
        self.assertEqual((r["page"], r["at"]), (2, 31))
        self.assertFalse(h.read_chat(self.home, "nope")["ok"])
        self.assertFalse(h.read_chat(self.home, "c0000000")["ok"])  # the start of several: none of them

    def test_as_text(self):
        t = h.as_text(h.read_chat(self.home, history_data.CHAT))
        self.assertIn("Photos from my phone", t)
        self.assertIn("(2 steps; --full lists them)", t)
        self.assertIn("* Bash: npm test (failed)", h.as_text(h.read_chat(self.home, history_data.CHAT), full=True))

    def test_reading_changes_nothing(self):
        path = os.path.join(self.home, "me", "agents.db")
        was = os.stat(path).st_mtime_ns
        for op in ("chats", "prompts", "chat"):
            h.answer(self.home, {"op": op, "q": "upload", "id": history_data.CHAT})
        self.assertEqual(os.stat(path).st_mtime_ns, was)

    def test_answer_takes_nothing_on_trust(self):
        for bad in ({}, {"op": "x"}, {"page": "-1"}, {"page": "9" * 30}, {"at": "x", "op": "chat", "id": history_data.CHAT},
                    {"when": "';", "project": 5}):
            self.assertIn("ok", h.answer(self.home, bad), bad)
        with tempfile.TemporaryDirectory() as empty:
            self.assertTrue(h.answer(empty, {})["empty"])
            self.assertFalse(h.answer(empty, {"op": "chat", "id": "x"})["ok"])

    def test_project(self):
        for cwd, want in (("/home/a/shop/src", "shop"), ("/home/a/.t3/worktrees/blog/t3-1", "blog"), ("/home/a", ""),
                          ("/home/a/.t3/scratch/x", ""), ("/tmp/x", ""), ("/Users/a/projects/app", "app"), (None, "")):
            self.assertEqual(h.project(cwd), want, cwd)

    # ---------- the page ----------

    def view(self, **q):
        ask = wh.query({k: [v] for k, v in q.items()} | {"w": [wh.words_put("x", q.get("q", ""))]}, "x")
        return wh.history_section(ask, h.answer(self.home, ask), "/_box", True)

    def test_pages(self):
        self.assertIn("<mark>upload</mark>", self.view(q="upload"))
        chat = self.view(chat=history_data.CHAT)
        self.assertIn("/_box/app?thread=" + history_data.ENV + "%2F", chat)
        self.assertIn(f"box me show &#x27;{history_data.CHAT}&#x27;", chat)
        self.assertIn("<b>What changed</b>", chat)
        self.assertIn("<th>Now</th>", chat)
        self.assertIn("<td><b>shown</b></td>", chat)
        self.assertIn("&lt;b&gt;clear&lt;/b&gt;", chat)  # an answer's own HTML is text
        self.assertIn("Show all of it", self.view(show="prompts"))
        self.assertIn("Nothing found", self.view(q="zebra"))
        self.assertIn("isn&#x27;t in your history", self.view(chat="nope"))
        self.assertNotIn("<script", self.view(q="<script>alert(1)</script>"))

    def test_markdown_is_safe(self):
        for bad in ("[x](javascript:alert(1))", "<img src=x onerror=a>", "```\n</pre><script>\n```", "`<b>`",
                    "[x](https://e.net/'onclick='a)", "| <script> | b |\n|---|---|\n| <img src=x> | 'onclick='a |"):
            out = wh.rich(bad)
            self.assertNotRegex(out, r"<(img|script)|href='javascript|href='[^']*'onclick", bad)

    def test_the_tab_asks_root_only_for_what_it_needs(self):
        asked = []

        def call(ip, who, action, **kw):
            asked.append(action)
            return h.answer(self.home, kw) if action == "history" else {"ok": True, "messages": []}
        with mock.patch.object(sbwebcore, "portal_call", call):
            page = sbwebpages.portal_page("gate", {"id": "x", "cf_jwt": "t", "display": "a", "login": "a"}, "alice", {},
                                          tab="history", pre=sbwebpages.page_query({"w": [wh.words_put("x", "upload")]}, "x"))
        self.assertEqual(sorted(asked), ["history", "msg"])
        self.assertIn("Fix photo upload", page)
        self.assertIn("data-tab='history' class='on'", page)

    def test_every_saved_text_is_escaped(self):
        bad = "<script>x</script>'\""
        with tempfile.TemporaryDirectory() as home:
            history_data.make(home, NOW)
            con = sbme.connect(sbme.db_path(home))
            with con:
                con.execute("UPDATE sessions SET title=?,cwd=?,box=?,agent=? WHERE id=?",
                            (bad, f"/home/a/{bad.replace('/', '')}", bad, "codex" + bad, history_data.CHAT))
                con.execute("UPDATE messages SET text=text||' '||? WHERE sid=?", (bad, history_data.CHAT))
                con.execute("UPDATE tool_calls SET name=?,input=? WHERE sid=?", (bad, bad, history_data.CHAT))
            con.close()
            for q in ({}, {"q": "script"}, {"show": "prompts"}, {"chat": history_data.CHAT, "q": bad}, {"project": bad}):
                ask = wh.query({k: [v] for k, v in q.items()} | {"w": [wh.words_put("x", q.get("q", ""))]}, "x")
                res = h.answer(home, ask)
                self.assertTrue(res["ok"], q)
                self.assertNotIn("<script", wh.history_section(ask, res, "/_box", True), q)

    # ---------- who may read what ----------

    def test_an_account_reads_only_its_own_folder(self):
        """Another account's chat id is just an unknown id: the reader opens the ~/me of the account it runs as."""
        with tempfile.TemporaryDirectory() as bob:
            history_data.make(bob, NOW, chats=False)
            for op in ("chat", "chats", "prompts"):
                res = h.answer(bob, {"op": op, "id": history_data.CHAT, "home": self.home, "user": "alice"})
                self.assertFalse(res.get("items") or res.get("turns"), op)
            self.assertIn("isn't in your history", h.answer(bob, {"op": "chat", "id": history_data.CHAT})["error"])

    def ask_root(self, req, who=None, friends=None, owner=False, signed_in=True):
        """(root's answer, the account it ran `box _portal history` as)."""
        ran = []

        def box_portal(pw, args, input_text=None):
            ran.append((pw.pw_name, args, input_text))
            return {"ok": True}
        cfg = dict(sb.DEFAULTS, CF_OWNER_EMAILS="ada@example.net", BOXES="birchbox=100.64.0.1 oakbox=100.64.0.2")
        with mock.patch.object(sb, "tailscale_whois", return_value=who), \
                mock.patch.object(sb, "tailscale_ip4", return_value="100.64.0.1"), \
                mock.patch.object(sb, "friend_users", return_value=friends or {}), \
                mock.patch.object(admin, "owner_t3_user", return_value=SimpleNamespace(pw_name="ada")), \
                mock.patch.object(sb, "user_by_email", return_value=(None if owner else "alice", {})), \
                mock.patch.object(sb, "email_taken", return_value=None), \
                mock.patch.object(admin, "cf_mode", return_value=True), \
                mock.patch.object(admin, "cf_email", return_value=None if not signed_in else
                                  "ada@example.net" if owner else "alice@example.net"), \
                mock.patch.object(admin.pwd, "getpwnam", side_effect=lambda n: SimpleNamespace(pw_name=n)), \
                mock.patch.object(admin, "box_portal", box_portal):
            return admin.handle_portal(cfg, "id", dict({"action": "history", "op": "chats"}, **req)), ran

    def test_a_friend_reads_as_themselves(self):
        who = {"id": "nAlice", "login": "alice@example.net", "node": "phone"}
        friends = {"alice": {"ts_id": "nAlice", "status": "active"}, "bob": {"ts_id": "nBob", "status": "active"}}
        res, ran = self.ask_root({"ip": "100.64.0.8", "ts_id": "nAlice", "id": history_data.CHAT}, who, friends)
        self.assertEqual((res["ok"], ran[0][0]), (True, "alice"))

    def test_asked_from_a_treehouse_machine_it_shows_nothing(self):
        """Everyone with an account on a machine sends from its address, and Tailscale names the machine's owner for it.
        So neither root nor the website may take such a request for that person, even when they have an account here."""
        who = {"id": "nAlice", "login": "alice@example.net", "display": "Alice", "node": "oakbox"}
        friends = {"alice": {"ts_id": "nAlice", "status": "active"}}
        ask = {"ts_id": "nAlice", "id": history_data.CHAT}
        self.assertTrue(self.ask_root(dict(ask, ip="100.64.0.8"), who, friends)[0]["ok"])  # her own phone
        for ip in ("100.64.0.2", "100.64.0.1", "127.0.0.1"):
            for op in ("chats", "prompts", "chat"):
                res, ran = self.ask_root(dict(ask, ip=ip, op=op), who, friends)
                self.assertEqual((res["ok"], ran), (False, []), (ip, op))

        def page(ip):
            """GET /me?tab=history as the website answers it to this address: (the page, what it asked root)."""
            asked, sent = [], []
            req = web.Handler.__new__(web.Handler)
            req.path, req.client_address, req.headers = f"/me?tab=history&chat={history_data.CHAT}", (ip, 1), {"Host": "x"}
            req.send = lambda code, body, *a, **k: sent.append(body)

            def call(ip_, who_, action, **kw):
                asked.append(action)
                return h.answer(self.home, kw) if action == "history" else {"ok": True, "messages": []}
            with mock.patch.object(sb, "tailscale_whois", return_value=who), \
                    mock.patch.object(sb, "tailscale_ip4", return_value="100.64.0.1"), \
                    mock.patch.object(sb, "boxes", return_value={"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}), \
                    mock.patch.object(sb, "friend_users", return_value=friends), \
                    mock.patch.object(web, "host_ok", return_value=True), \
                    mock.patch.object(sbwebcore, "SELF_IP", "100.64.0.1"), \
                    mock.patch.object(sbwebcore, "portal_call", call):
                req.do_GET()
            return sent[0], asked
        self.assertIn("Fix photo upload", page("100.64.0.8")[0])
        for ip in ("100.64.0.2", "::ffff:100.64.0.2", "100.64.0.1"):
            body, asked = page(ip)
            self.assertNotIn("Fix photo upload", body, ip)
            self.assertEqual(asked, [], ip)

    def test_the_public_site_uses_the_signed_in_account(self):
        for owner, want in ((False, "alice"), (True, "ada")):
            res, ran = self.ask_root({"cf_jwt": "t", "user": "bob", "name": "bob"}, friends={"alice": {"status": "active"}},
                                     owner=owner)
            self.assertEqual((res["ok"], ran[0][0]), (True, want))
            self.assertNotIn("bob", ran[0][2])  # no field of the request picks the account
        self.assertFalse(self.ask_root({"cf_jwt": "bad"}, friends={}, signed_in=False)[0]["ok"])

    def test_search_words_stay_out_of_the_address(self):
        to = wh.search_url("/_box", {"words": "my secret plan", "when": "week", "chat": history_data.CHAT, "token": "t"}, "x")
        self.assertNotRegex(to, "secret|plan")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(to).query)
        self.assertEqual([wh.query(q, "x")[k] for k in ("q", "when", "id", "op")], ["my secret plan", "week", history_data.CHAT, "chat"])
        theirs = wh.query(q, "someone else")
        self.assertEqual((theirs["q"], theirs["lost"]), ("", True))
        self.assertEqual(wh.query({"q": ["typed in the address"]}, "x")["q"], "")
        page = wh.history_section(wh.query(q, "x"), h.answer(self.home, wh.query(q, "x")), "/_box", True)
        self.assertNotRegex("".join(re.findall(r"href='[^']*'", page)), "secret|plan")


if __name__ == "__main__":
    unittest.main()
