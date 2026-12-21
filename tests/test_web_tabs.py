"""The dashboard's tabs and in-place results (lib/sharedbox-web): which tab a ?tab= shows, where a button's result
goes, the fetch answer (the page with the result in the card the button was pressed in) and the redirect without
JavaScript (same tab, #card). Stdlib only, no root, no network:
    python3 -m unittest discover -s tests -v"""

import email.parser
import importlib.machinery
import importlib.util
import io
import os
import re
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbwebaccount  # noqa: E402
import sbwebcore  # noqa: E402
import sbwebevents  # noqa: E402
import sbwebhtml  # noqa: E402
import sbwebpages  # noqa: E402
import sbwebstats  # noqa: E402
import sbwebusage  # noqa: E402

LIB = sbtestenv.LIB


def load_web():
    loader = importlib.machinery.SourceFileLoader("sbweb_tabs", os.path.join(LIB, "sharedbox-web"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbweb_tabs", loader))
    loader.exec_module(mod)
    return mod


w = load_web()


class Tabs(unittest.TestCase):
    def test_resolve_tab(self):
        for t in ("home", "messages", "servers", "machines", "account"):
            self.assertEqual(sbwebpages.resolve_tab(t), t)
            self.assertEqual(sbwebpages.resolve_tab(t, owner=True), t)
        for t in ("", "nope", "people", "requests", "settings", "admin", "<x>"):
            self.assertEqual(sbwebpages.resolve_tab(t), "home", t)  # a friend never gets the owner's tabs
        self.assertEqual(sbwebpages.resolve_tab("settings", owner=True), "settings")
        self.assertEqual(sbwebpages.resolve_tab("admin", owner=True), "people")  # old ?tab=admin / #admin links
        self.assertEqual(sbwebpages.resolve_tab("requests", owner=True), "people")  # the Requests tab is gone
        self.assertEqual(sbwebpages.resolve_tab("boxes", owner=True), "machines")  # the old owner-only Boxes tab
        self.assertEqual(sbwebpages.resolve_tab("boxes"), "machines")  # everyone has Machines now

    def test_tab_bar(self):
        bar = sbwebpages.tab_bar("/_box", sbwebpages.page_tabs(), "servers", {"messages": (3, "")})
        self.assertEqual(bar.count("aria-current='page'"), 1)
        self.assertIn("href='/_box/me?tab=servers' data-tab='servers' class='on' aria-current='page'", bar)
        self.assertIn("Messages<span class='pill '>3</span>", bar)
        self.assertNotIn("tsep", bar)
        self.assertNotIn("tab=requests", bar)
        owner = sbwebpages.tab_bar("/_box", sbwebpages.page_tabs(True), "home", owner=True)
        self.assertEqual(owner.count("tsep"), 1)  # one bar: the admin tabs after a divider
        self.assertLess(owner.index("data-tab='account'"), owner.index("tsep"))
        self.assertLess(owner.index("tsep"), owner.index("data-tab='people'"))
        # old #card links: only to tabs this person has
        self.assertIn("&quot;running&quot;: &quot;servers&quot;", bar)
        self.assertNotIn("&quot;admin&quot;", bar)
        self.assertIn("&quot;admin&quot;", owner)

    def test_place_of(self):
        cases = [({"_view": "serve-logs"}, ("servers", "servers")), ({"_view": "shared-ctl"}, ("servers", "shared")),
                 ({"_view": "running-ctl"}, ("servers", "running")), ({"_view": "msg"}, ("messages", "messages")),
                 ({"_view": "where"}, ("home", "people")), ({"_view": "telegram"}, ("account", "account")),
                 ({"_view": "restore"}, ("account", "archive")), ({"_view": "add-key"}, ("account", "more")),
                 ({"_view": "login", "key": "gh"}, ("account", "account")),
                 ({"_view": "login", "key": "claude"}, ("home", "start")), ({"_view": "t3prompt"}, ("home", "start")),
                 ({"ok": False, "error": "x"}, ("home", "start")), ({"_view": "request-done"}, ("home", "start")),
                 ({"_view": "request-update"}, ("settings", "update")), ({"_view": "invite"}, ("people", "invite")),
                 ({"_view": "hackathon"}, ("settings", "hackathon"))]
        for res, want in cases:
            self.assertEqual(sbwebpages.place_of(res), want, res)

    def test_result_place_trusts_the_page_only_with_valid_names(self):
        res = {"_view": "login", "key": "t3connect"}
        self.assertEqual(sbwebpages.result_place(res, {}), ("home", "start"))
        self.assertEqual(sbwebpages.result_place(res, {"_tab": "account", "_card": "account"}), ("account", "account"))
        for bad in ({"_tab": "account", "_card": "x' onload='y"}, {"_tab": "requests", "_card": "requests"},
                    {"_tab": "account"}, {"_card": "account"}, {"_tab": "account", "_card": "A"}):
            self.assertEqual(sbwebpages.result_place(res, bad), ("home", "start"), bad)
        self.assertEqual(sbwebpages.result_place(res, {"_tab": "people", "_card": "friends"}, owner=True),
                         ("people", "friends"))  # an owner tab, for the owner

    def test_redirect_url(self):
        self.assertEqual(sbwebpages.redirect_url("/_box", "abc", "servers", "running"), "/_box/me?r=abc&tab=servers#running")
        self.assertEqual(sbwebpages.redirect_url("", "abc", "home", "people"), "/me?r=abc&tab=home#people")
        self.assertEqual(sbwebpages.redirect_url("/_box", "abc", "home", "bad card!"), "/_box/me?r=abc&tab=home")

    def test_page_script(self):
        js = sbwebpages.page_script()
        self.assertIn('"X-Requested-With":"fetch"', js)
        self.assertIn('body.set("_card"', js)
        self.assertNotIn("fetch(f.action", js)  # every form has a hidden input named "action" that shadows it
        self.assertNotIn("</script>", js[:-len("</script>")])  # the failure notice can't end the script early

    def test_flash(self):
        fid = w.flash_put("u1", {"ok": True, "message": "hi"}, "servers")
        self.assertEqual(w.flash_get(fid, "u1"), ({"ok": True, "message": "hi"}, "servers"))
        self.assertEqual(w.flash_get(fid, "someone else"), (None, ""))
        self.assertEqual(w.flash_get("nope", "u1"), (None, ""))

    def test_slot(self):
        s = sbwebhtml.Slot("running", "<p>done</p>")
        self.assertEqual(s("servers"), "<div class='out' data-out></div>")
        self.assertEqual(s("running"), "<div class='out' data-out><p>done</p></div>")
        self.assertTrue(s.used)
        self.assertEqual(s("running"), "<div class='out' data-out></div>")  # shown once
        self.assertIn("<p>done</p>", sbwebpages.tab_body("home", ["<b>x</b>"], sbwebhtml.Slot("gone", "<p>done</p>"), "<p>done</p>"))


class Posts(unittest.TestCase):
    """portal_post through GateHandler: a fetch from the page gets the page back with the result in the card it
    named; a plain form post gets a redirect to the same tab and card, and the GET after it shows the result there."""
    EMAIL = "friend@example.com"

    def setUp(self):
        self._orig = (sbwebcore.portal_call, w.sb.user_by_email)
        self.friend = {"email": self.EMAIL, "status": "active"}
        w.sb.user_by_email = lambda e, users=None: ("sam", self.friend) if e == self.EMAIL else (None, None)

        def portal_call(ip, who, action, **kw):
            if action == "status":
                return {"ok": True, "ssh": True, "logins": {"claude": {"label": "claude", "ok": True}},
                        "t3": {"url": "http://100.64.0.5:31000/", "running": True},
                        "servers": [{"name": "blog", "state": "running", "port": "31003"}], "running": []}
            if action == "serve-logs":
                return {"ok": True, "name": kw.get("key"), "lines": ["line one", "line <b>two</b>"]}
            if action == "shared-ls":
                return {"ok": True, "servers": []}
            return {"ok": False, "error": "unexpected"}
        sbwebcore.portal_call = portal_call
        w.portal_rate.clear()

    def tearDown(self):
        sbwebcore.portal_call, w.sb.user_by_email = self._orig
        w.portal_rate.clear()

    def handler(self, method, path, body=b"", headers=()):
        h = object.__new__(w.GateHandler)
        raw = f"X-Sharedbox-Cf-Email: {self.EMAIL}\r\nX-Sharedbox-Cf-Jwt: jwt\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in headers)
        if method == "POST":
            raw += f"Content-Length: {len(body)}\r\n"
        h.headers = email.parser.Parser().parsestr(raw + "\r\n")
        h.path, h.rfile = path, io.BytesIO(body)
        out = {}

        def send(code, data, ctype="text/html; charset=utf-8", headers=()):
            out.update(code=code, body=data, headers=dict(headers))
        h.send = send
        getattr(h, "do_" + method)()
        return out

    def post(self, fields, headers=()):
        who = w.cf_who(self.EMAIL, "jwt")
        body = urllib.parse.urlencode(dict(fields, token=sbwebcore.token_for("gate", who["id"]))).encode()
        return self.handler("POST", "/_box/me", body, headers)

    @staticmethod
    def card(page, cid):
        """The HTML of the card with this data-card, up to the next card."""
        i = page.index(f"data-card='{cid}'")
        j = page.find("data-card=", i + 10)
        return page[i:j if j > 0 else None]

    def test_fetch_answers_with_the_card(self):
        r = self.post({"action": "serve-logs", "key": "blog", "_tab": "servers", "_card": "servers"},
                      (("X-Requested-With", "fetch"),))
        self.assertEqual(r["code"], 200)
        self.assertEqual(r["headers"].get("X-Treehouse-Card"), "servers")
        card = self.card(r["body"], "servers")
        self.assertIn("<pre class=\"logs\"", card)
        self.assertIn("line &lt;b&gt;two&lt;/b&gt;", card)
        self.assertIn("data-tab='servers' class='on'", r["body"])
        self.assertEqual(r["body"].count("pre class=\"logs\""), 1)

    def test_plain_post_redirects_to_the_same_tab_and_card(self):
        r = self.post({"action": "serve-logs", "key": "blog"})
        self.assertEqual(r["code"], 303)
        loc = r["headers"]["Location"]
        m = re.fullmatch(r"/_box/me\?r=([\w-]+)&tab=servers#servers", loc)
        self.assertTrue(m, loc)
        g = self.handler("GET", loc.split("#")[0])
        self.assertEqual(g["code"], 200)
        self.assertIn("<pre class=\"logs\"", self.card(g["body"], "servers"))

    def test_expired_form_in_the_card(self):
        who = w.cf_who(self.EMAIL, "jwt")
        assert who
        body = urllib.parse.urlencode({"token": "wrong", "action": "serve-logs", "key": "blog", "_tab": "servers",
                                       "_card": "servers"}).encode()
        r = self.handler("POST", "/_box/me", body, (("X-Requested-With", "fetch"),))
        self.assertEqual(r["code"], 400)
        self.assertIn("Form expired", self.card(r["body"], "servers"))

    def test_unknown_action_without_js(self):
        r = self.post({"action": "nope"})
        self.assertEqual(r["code"], 303)
        self.assertTrue(r["headers"]["Location"].endswith("&tab=home#start"), r["headers"])



class Antigravity(unittest.TestCase):
    """Sign in with Google Gemini: the start card offers it, the paste-code finish says how to turn it on in T3,
    the owner's Account tab has the same logins as friends."""
    EMAIL, handler, post, tearDown = Posts.EMAIL, Posts.handler, Posts.post, Posts.tearDown
    card = staticmethod(Posts.card)

    def setUp(self):
        Posts.setUp(self)
        self.logins = {"claude": {"label": "Claude", "ok": False},
                       "antigravity": {"label": "Google (Antigravity)", "ok": False}}
        self.calls = []

        def portal_call(ip, who, action, **kw):
            self.calls.append((action, kw))
            if action == "status":
                return {"ok": True, "ssh": True, "logins": self.logins, "running": [], "servers": [],
                        "t3": {"url": "http://100.64.0.5:31000/", "running": True}}
            if action == "login":
                return {"ok": True, "url": "https://accounts.google.com/o/oauth2/auth?x=1", "code": None, "paste": True}
            if action == "code":
                self.logins["antigravity"]["ok"] = True
                return {"ok": True, "done": True}
            return {"ok": True}
        sbwebcore.portal_call = portal_call

    def test_start_card_offers_google(self):
        page = self.handler("GET", "/_box/me")["body"]
        self.assertIn("Sign in with Claude", page)
        self.assertIn("Sign in with Google Gemini", page)

    def test_paste_login_then_t3_note(self):
        r = self.post({"action": "login", "key": "antigravity"}, (("X-Requested-With", "fetch"),))
        card = self.card(r["body"], "start")
        self.assertIn("accounts.google.com", card)
        self.assertIn("name=\"code\"", card)
        r = self.post({"action": "code", "key": "antigravity", "code": "4/0AbCd-eF_gh"}, (("X-Requested-With", "fetch"),))
        self.assertIn(("code", {"key": "antigravity", "code": "4/0AbCd-eF_gh"}), self.calls)
        self.assertIn("Settings &gt; Providers &gt; Antigravity", r["body"])

    def test_rows(self):
        btn = sbwebhtml.portal_btn("tok", "/_box")
        page = sbwebaccount.ai_accounts_section({"box": "here", "boxes": {}}, {"antigravity": {"ok": False}}, btn, "tok", "/_box")
        self.assertIn("Google Gemini", page)
        self.assertIn("Sign in to Google Gemini on", page)
        self.assertIn("T3 keeps its own sign-in", page)
        rows = sbwebaccount.owner_login_rows({"accounts": {"gh": "octo"}}, {"claude": {"ok": True}, "gh": {"ok": True}}, btn)
        self.assertEqual([r[0] for r in rows], ["GitHub"])  # Claude/ChatGPT/Google: the per-machine table
        self.assertIn("as octo", rows[0][1])
        rows = sbwebaccount.owner_login_rows({}, {"gh": {"ok": False}}, btn)
        self.assertIn("Connect GitHub", rows[0][2])

    def test_owner_logins_allowed_on_both_sides(self):
        self.assertEqual(sbwebpages.place_of({"_view": "code", "key": "antigravity"}, owner=True), ("account", "account"))
        self.assertEqual(sbwebpages.place_of({"_view": "login", "key": "antigravity"}), ("home", "start"))
        adm = load_admin()
        for act in ("login", "code", "check", "peer-login", "peer-check"):
            self.assertIn(act, w.OWNER_ACTIONS)
            self.assertIn(act, adm.OWNER_PORTAL_ACTIONS)
        self.assertIn("antigravity", adm.PORTAL_KEYS)
        # every action the owner's page may send, root lets the owner's account do
        self.assertEqual(set(w.OWNER_ACTIONS) - set(adm.OWNER_PORTAL_ACTIONS), set())


def load_admin():
    loader = importlib.machinery.SourceFileLoader("sbadmin_tabs", os.path.join(LIB, "sharedbox-admin"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbadmin_tabs", loader))
    loader.exec_module(mod)
    return mod



class PrivateActivity(unittest.TestCase):
    def test_activity_hides_people_who_chose_privacy(self):
        """"Show when I was last active: off" holds in the Activity section too (it showed their CPU line)."""
        import time
        from unittest import mock
        now = time.time()
        rows = [{"ts": now - 600 + 60 * i, "users": {"ada": [i * 30.0, 1 << 20], "bob": [i * 30.0, 1 << 20]}}
                for i in range(10)]
        with mock.patch.object(sbwebstats, "metrics_tail", lambda r: rows), \
                mock.patch.object(sbwebstats.sbwhere, "load", lambda: {"bob": {"private": True}}), \
                mock.patch.object(w.sb, "friend_users", lambda: ["ada", "bob"]), \
                mock.patch.object(sbwebevents, "own_events", lambda *a, **k: []), \
                mock.patch.object(sbwebevents, "box_feed", lambda *a, **k: []):
            seen_by_ada = sbwebusage.activity_section("ada")
            seen_by_bob = sbwebusage.activity_section("bob")
        self.assertIn("<b>ada</b>", seen_by_ada)
        self.assertNotIn("<b>bob</b>", seen_by_ada)
        self.assertIn("<b>bob</b>", seen_by_bob)     # their own line stays theirs


class EventWording(unittest.TestCase):
    def test_every_logged_kind_has_a_sentence(self):
        """A kind without one showed as raw words and field names ("treehouse update failed · error ..."), and failures
        weren't flagged. Every log_event("kind") in lib/ needs an EVENT_TEXT entry or EVENT_INTERNAL."""
        import glob
        kinds = set()
        for path in glob.glob(os.path.join(LIB, "*")):
            if os.path.isfile(path):
                with open(path, errors="replace") as f:
                    kinds |= set(re.findall(r'log_event\("([a-z_]+)"', f.read()))
        kinds.discard("request_")   # "request_" + state: request_done/declined/failed have entries
        self.assertEqual(sorted(k for k in kinds if k not in sbwebevents.EVENT_TEXT and k not in sbwebevents.EVENT_INTERNAL), [])
        txt = sbwebevents.event_text({"kind": "treehouse_update_failed", "user": "auto", "error": "Traceback ..."})
        self.assertNotIn("Traceback", txt)


if __name__ == "__main__":
    unittest.main()
