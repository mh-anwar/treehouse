"""The History tab and `box me chats|prompts|show` (lib/sbhistory.py, lib/sbwebhistory.py) on made-up chats. Stdlib only,
no root, no network:
    python3 -m unittest tests.test_history -v"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import history_data  # noqa: E402
import sbhistory as h  # noqa: E402
import sbwebhistory as wh  # noqa: E402
import sbwebcore  # noqa: E402
import sbwebpages  # noqa: E402

NOW = int(time.time())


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
        ask = wh.query({k: [v] for k, v in q.items()})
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
                                          tab="history", pre=sbwebpages.page_query({"q": ["upload"]}))
        self.assertEqual(sorted(asked), ["history", "msg"])
        self.assertIn("Fix photo upload", page)
        self.assertIn("data-tab='history' class='on'", page)


if __name__ == "__main__":
    unittest.main()
