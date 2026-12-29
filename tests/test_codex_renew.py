"""One ChatGPT sign-in on several machines (lib/sbboxaccounts.py): its refresh token works once, so one machine renews it for
all, a renewal goes out at once, and an old copy asks the group before it is called signed out. Every machine here is a
home of its own with the real code in it; ChatGPT, Codex and the way between the machines are made up.
    python3 -m unittest tests.test_codex_renew -v"""

import base64
import contextlib
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)
from test_agent_launchers import tools  # noqa: E402

DAY = 86400


def jwt(**claims):
    return "x." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".x"


def sign_in(rt, ago=0, life=10 * DAY, who="ada", clock=0):
    """auth.json as Codex saves it, made `ago` seconds ago. clock: how far off that machine's own clock was."""
    made = int(time.time()) - ago
    at = datetime.datetime.fromtimestamp(made + clock, datetime.timezone.utc).isoformat()
    return json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": at, "tokens": {
        "id_token": jwt(sub=who, email=who + "@example.net"), "access_token": jwt(iat=made, exp=made + life),
        "refresh_token": rt, "account_id": "acc-" + who}})


class ChatGPT:
    """Renews a sign-in once per refresh token."""

    def __init__(self):
        self.asked, self.good, self.mu = [], {"rt-0"}, threading.Lock()

    def renew(self, rt):
        with self.mu:
            self.asked.append(rt)
            if rt not in self.good:
                return None
            self.good = {f"rt-{len(self.asked)}"}
            return sign_in(*self.good)


class Machine:
    """One machine: the modules loaded for a home of its own."""

    def __init__(self, name, net):
        self.name, self.net, self.up, self.old, self.drop = name, net, True, False, ()
        self.home = tempfile.mkdtemp(prefix=f"sbrenew-{name}-")
        home, os.environ["HOME"] = os.environ.get("HOME"), self.home
        try:
            self.box = sbtestenv.load_box()
        finally:
            os.environ["HOME"] = home
        self.started = []
        b = self.box
        b.me_box = lambda: name
        b.fed_nudge = lambda: None
        b.codex_watch = lambda: None
        b.sctl = lambda *a, **k: self.started.append(a)
        b.fed_peers = lambda: {m: "" for m, v in net.m.items() if m != name and v.up}
        b.fed_send_json = self.send
        self.real_server, b._codex_server = b._codex_server, self.codex
        b.codex_dead = self.dead

    @property
    def rt(self):
        return json.loads(self.box.account_read("codex") or '{"tokens": {"refresh_token": ""}}')["tokens"]["refresh_token"]

    def write(self, text):
        path = self.box.CODEX_AUTH
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".new", "w") as f:
            f.write(text)
        os.replace(path + ".new", path)

    @contextlib.contextmanager
    def codex(self, limit):
        def send(m):
            if m["method"] == "account/read" and m["params"]["refreshToken"] and self.up:
                self.renew()
        yield send, iter([{"id": 3}])

    def renew(self):
        new = self.net.chatgpt.renew(self.rt)
        if new:
            self.write(new)
        return bool(new)

    def dead(self):
        """Codex itself: a valid access token works; at its end it renews, which works once per token."""
        end = self.box._codex_times(self.box.account_read("codex"))[1]
        return end <= time.time() + 300 and not self.renew()

    def send(self, peer, cmd, input_text=None, timeout=120):
        to = self.net.m[peer]
        act, *args = cmd.split()[2:]
        if not (self.up and to.up) or act in to.drop:
            return {"ok": False, "error": "no answer"}
        self.net.calls.append((self.name, peer, cmd))
        if act == "accounts-info":
            info = to.box.accounts_info()
            if to.old:
                info["accounts"] = {k: {"group": v["group"], "age": v["age"]} for k, v in info["accounts"].items()}
            return info
        if act == "account-put":
            req = json.loads(input_text)
            self.net.put.append((self.name, peer, json.loads(req["text"])["tokens"]["refresh_token"]))
            if to.old:      # by the machines' clocks, whatever ChatGPT says
                b = to.box
                if req["group"] != b.account_group("codex") or req["age"] <= b.account_age("codex"):
                    return {"ok": True, "kept": True}
                to.write(req["text"])
                return {"ok": True}
            return to.box.account_put(req)
        if act == "account-push":
            to.box.account_push([args[1]] if len(args) > 1 else sorted(to.box.fed_peers()), keys=("codex",))
            return {"ok": True}
        if act == "account-renew-ok" and not to.old:
            return to.box.codex_promise(json.loads(input_text))
        if act == "account-group-set":
            error = to.box.set_account_group(args[0], "" if args[1] == "-" else args[1])
            return {"ok": not error, "error": error}
        return {"ok": False, "error": "unknown action"}


class Net:
    def __init__(self, *names):
        self.m, self.calls, self.put, self.chatgpt = {}, [], [], ChatGPT()
        for n in names:
            self.m[n] = Machine(n, self)


NEAR = 9 * DAY + 60     # how old a sign-in is when its group renews it: a day before its end


class Fleet(unittest.TestCase):
    def setUp(self):
        self.net = Net("ashbox", "birchbox", "oakbox")
        self.ash, self.birch, self.oak = self.all = tuple(self.net.m.values())
        for m in self.all:
            self.addCleanup(shutil.rmtree, m.home, True)
        for p in (mock.patch.object(self.ash.box.sb, "boxes", return_value=dict.fromkeys(self.net.m, "")),
                  *(mock.patch.object(m.box, "WORK_WAIT", 0.3) for m in self.all)):
            p.start()
            self.addCleanup(p.stop)

    def all_have(self, text, *machines):
        for m in machines or self.all:
            m.write(text)
            m.box.codex_observe()

    def ready(self, text):
        """As after the first tick of each: everyone has it, and knows who shares with whom."""
        self.all_have(text)
        for m in self.all:
            m.box.account_tick()
        self.net.calls.clear()

    def rts(self):
        return [m.rt for m in self.all]

    @contextlib.contextmanager
    def renewing(self, m):
        """While m's renewal is under way: ChatGPT renewed it, and Codex hasn't saved it yet."""
        begun, go, real = threading.Event(), threading.Event(), m.renew

        def slow():
            begun.set()
            go.wait(20)
            return real()
        m.renew = slow
        t = threading.Thread(target=m.box.codex_pass)
        t.start()
        self.assertTrue(begun.wait(10))
        try:
            yield
        finally:
            m.renew = real
            go.set()
            t.join(20)


class Renewing(Fleet):
    def test_one_machine_renews_long_before_the_end_and_all_have_it_at_once(self):
        self.all_have(sign_in("rt-0", 8 * DAY))
        for m in self.all:
            m.box.codex_pass()
        self.assertEqual((self.net.chatgpt.asked, self.net.calls), ([], []))     # two days left: nobody even asks
        self.all_have(sign_in("rt-0", NEAR))
        self.oak.box.codex_pass()
        self.birch.box.codex_pass()
        self.assertEqual(self.net.chatgpt.asked, [])         # not the first name
        self.ash.box.codex_pass()
        self.assertEqual(self.rts(), ["rt-1"] * 3)
        for m in self.all:
            m.box.codex_pass()
        self.assertEqual(self.net.chatgpt.asked, ["rt-0"])

    def test_no_renewal_ahead_unless_every_machine_agrees(self):
        """One lost answer, an older treehouse or a machine that is off: not now."""
        for case in ("off", "old", "accounts-info", "account-renew-ok", "busy", "promised", ""):
            with self.subTest(case):
                self.setUp()
                self.ready(sign_in("rt-0", NEAR))
                self.oak.up, self.oak.old = case != "off", case == "old"
                self.oak.drop = (case,)
                if case == "promised":
                    self.assertTrue(self.ash.box.codex_promise({"from": "oakbox", "who": "x", "issued": 1 << 39})["ok"])
                with self.oak.box._account_work(("codex",), 0) if case == "busy" else contextlib.nullcontext():
                    for m in self.all:
                        m.box.codex_pass()
                self.assertEqual(self.net.chatgpt.asked, [] if case else ["rt-0"])

    def test_two_that_both_think_it_is_their_turn(self):
        self.ready(sign_in("rt-0", NEAR))
        self.birch.box.me_box = lambda: "aaa"                # it takes itself for the first, and so does ashbox
        ts = [threading.Thread(target=m.box.codex_pass) for m in (self.ash, self.birch)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        for m in self.all:
            m.box.codex_pass()
        self.assertLessEqual(len(self.net.chatgpt.asked), 1)

    def test_a_group_change_waits_for_a_renewal(self):
        self.all_have(sign_in("rt-0", NEAR), self.ash, self.birch)
        self.oak.write(sign_in("rt-b", 3600, who="bob"))
        self.oak.box.set_account_group("codex", "work")
        for m in self.all:
            m.box.account_tick()
        with self.renewing(self.ash):
            self.assertIn("Try again", self.ash.box.set_account_group("codex", "work"))
            self.assertIn("Try again", self.ash.box.portal_logout("codex")["error"])
        self.assertEqual(self.rts(), ["rt-1", "rt-1", "rt-b"])
        self.assertEqual(self.ash.box.set_account_group("codex", "work"), "")
        self.ash.renew()                                     # Codex renews what it brought along, in the new group
        self.ash.box.codex_changed()
        self.assertEqual(self.oak.rt, "rt-b")
        self.assertNotIn(("ashbox", "oakbox"), [p[:2] for p in self.net.put])    # it never even left
        self.oak.box.codex_changed()
        self.assertEqual(self.ash.rt, "rt-b")                # and the group's own takes its place

    def test_back_in_a_group_of_the_same_account_with_the_only_good_copy(self):
        self.all_have(sign_in("rt-0", DAY))
        self.assertEqual(self.ash.box.set_account_group("codex", "ashbox"), "")
        self.ash.renew()
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-1", "rt-0", "rt-0"])
        self.assertEqual(self.ash.box.set_account_group("codex", ""), "")
        self.birch.box.codex_changed()
        self.ash.box.codex_pass()
        self.assertEqual(self.rts(), ["rt-1"] * 3)

    def test_two_accounts_in_one_group_stay_apart(self):
        self.all_have(sign_in("rt-0", NEAR), self.ash, self.birch)
        self.oak.write(sign_in("rt-b", 60, who="bob"))
        for chosen in (False, True):
            if chosen:
                for m in self.all:
                    self.assertEqual(m.box.set_account_group("codex", "work"), "")
                    with m.box.sb.file_lock(m.box.ACCOUNTS_CONF + ".lock"):
                        m.box._not_stale("codex")
            for m in self.all:
                m.box.codex_changed()
            self.assertEqual(self.rts(), ["rt-0", "rt-0", "rt-b"])
        self.assertEqual(self.net.put, [])

    def test_an_upgraded_private_group_is_found_before_anything_is_sent(self):
        """birchbox and ashbox shared one since before the upgrade; only ashbox knows. A targeted request must not leak it."""
        self.all_have(sign_in("rt-0", DAY), self.ash, self.birch)
        self.oak.write(sign_in("rt-old", 2 * DAY))
        self.ash.box.sb.write_json(self.mk(self.ash.box.ACCOUNTS_CONF), {"groups": {"codex": "birchbox"}})
        self.ash.up = False
        self.birch.box.account_push(["oakbox"], keys=("codex",))
        self.assertEqual(self.net.put, [])                   # not certain while ashbox doesn't answer
        self.ash.up = True
        self.birch.box.account_push(["oakbox"], keys=("codex",))
        self.assertEqual(self.net.put, [])
        self.assertEqual(self.birch.box.account_group("codex"), "birchbox")
        self.birch.write(sign_in("rt-1"))
        self.birch.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-1", "rt-1", "rt-old"])

    def test_the_receivers_own_upgraded_group_is_found_too(self):
        self.oak.write(sign_in("rt-new", 60))
        self.birch.write(sign_in("rt-0", DAY))
        self.ash.box.sb.write_json(self.mk(self.ash.box.ACCOUNTS_CONF), {"groups": {"codex": "birchbox"}})
        for up in (False, True):
            self.ash.up = up
            self.birch.old = not self.birch.old              # also when that one can't say that it isn't sure
            self.oak.box.account_push(["birchbox"], keys=("codex",))
            self.assertEqual(self.net.put, [])

    def mk(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def test_once_everyone_was_heard_a_machine_that_is_off_holds_nothing_up(self):
        self.all_have(sign_in("rt-0", DAY))
        for m in self.all:
            m.box.account_tick()
        self.oak.up = False
        self.ash.renew()
        self.ash.box.codex_changed()
        self.assertEqual(self.birch.rt, "rt-1")

    def test_sign_out_hands_the_only_good_copy_over_first(self):
        self.all_have(sign_in("rt-0", DAY))
        self.ash.renew()                                     # saved, not delivered
        self.assertTrue(self.ash.box.portal_logout("codex")["ok"])
        self.assertEqual(self.rts(), ["", "rt-1", "rt-1"])

    def test_sign_out_says_so_when_nobody_can_take_it(self):
        self.all_have(sign_in("rt-0", DAY))
        for m in self.all:
            m.box.account_tick()
        self.birch.up = self.oak.up = False
        self.ash.renew()
        for error in (self.ash.box.portal_logout("codex").get("error"), self.ash.box.set_account_group("codex", "work")):
            self.assertIn("birchbox, oakbox", error)
        self.assertEqual((self.ash.rt, self.ash.box.account_group("codex")), ("rt-1", ""))
        self.birch.up = True
        self.ash.box.codex_changed()
        self.birch.up = False
        self.assertTrue(self.ash.box.portal_logout("codex")["ok"])   # birchbox has it since

    def test_a_renewal_saved_in_the_last_moment_is_handed_over_too(self):
        for way, now in (("out", 0), ("move", 0), ("out", int(time.time()))):    # the last: issued in the same second as the old one
            with self.subTest(way=way, now=now):
                self.setUp()
                self.ready(sign_in("rt-0", 0 if now else DAY))
                real, left = self.ash.box._codex_file, [1]

                def saving():
                    if left and self.ash.rt:                 # Codex got its lock first
                        left.clear()
                        self.ash.renew()
                    return real()
                clock = mock.patch.object(time, "time", return_value=now) if now else contextlib.nullcontext()
                with mock.patch.object(self.ash.box, "_codex_file", saving), clock:
                    if way == "out":
                        said = self.ash.box.portal_logout("codex").get("error")
                    else:
                        said = self.ash.box.set_account_group("codex", "work")
                if said:
                    self.assertEqual(self.ash.rt, "rt-1")    # it can't be told apart from the old one: kept
                else:
                    self.assertEqual((self.birch.rt, self.oak.rt), ("rt-1", "rt-1"))

    def test_codex_cannot_save_between_the_last_look_and_the_removal(self):
        self.ready(sign_in("rt-0", DAY))
        import fcntl
        real, seen = self.ash.box._set_account_group, []

        def leaving(key, g):
            with open(self.ash.box.CODEX_AUTH + ".lock") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except BlockingIOError:
                    seen.append("held")
            return real(key, g)
        with mock.patch.object(self.ash.box, "_set_account_group", leaving):
            self.assertTrue(self.ash.box.portal_logout("codex")["ok"])
        self.assertEqual((seen, self.ash.rt), (["held"], ""))

    def test_a_third_machine_that_never_answered_holds_up_only_what_depends_on_it(self):
        self.all_have(sign_in("rt-0", DAY))
        self.oak.up = False
        for m in (self.ash, self.birch):
            m.box.account_tick()
        self.ash.renew()
        self.ash.box.codex_changed()
        self.assertEqual((self.ash.rt, self.birch.rt), ("rt-1", "rt-1"))     # they shared it already
        self.birch.write(sign_in("rt-2", -5))
        self.birch.box.codex_changed()
        self.assertEqual((self.ash.rt, self.birch.rt), ("rt-2", "rt-2"))
        self.birch.write(sign_in("rt-x", 60))                # the same account, but signed in there by itself
        os.unlink(self.birch.box.CODEX_NOTES)
        self.net.put.clear()
        self.ash.write(sign_in("rt-y"))
        os.unlink(self.ash.box.CODEX_NOTES)
        self.ash.box.codex_changed()
        self.assertEqual(self.net.put, [])                   # oakbox may be in a private group with one of them
        self.assertEqual(self.ash.box.account_groups("codex")["birchbox"]["waits"], ["oakbox"])
        self.assertEqual(self.ash.box.account_groups("codex")["ashbox"]["waits"], ["oakbox"])
        self.oak.up = True
        for m in (self.birch, self.ash):
            m.box.account_tick()
            m.box.codex_changed()
        self.assertEqual(self.birch.rt, "rt-y")
        self.assertEqual(self.ash.box.account_groups("codex")["birchbox"]["waits"], [])

    def test_a_new_machine_needs_only_what_was_heard_before(self):
        self.ready(sign_in("rt-0", DAY))
        self.oak.up = False
        for f in (self.birch.box.CODEX_AUTH, self.birch.box.CODEX_NOTES, self.birch.box.ACCOUNTS_CONF):
            os.unlink(f)                                     # as set up just now; oakbox is off since before
        self.ash.box.codex_changed()
        self.assertEqual(self.birch.rt, "rt-0")

    def test_the_same_login_counts_when_nothing_was_noted_yet(self):
        def login(rt, ago):
            d = json.loads(sign_in(rt, ago))
            d["tokens"]["login_owner_id"] = "one"
            return json.dumps(d)
        self.birch.write(login("rt-0", DAY))
        self.ash.write(login("rt-1", 60))                    # renewed right after the update, before its first tick
        self.oak.up = False
        self.ash.box.codex_changed()
        self.assertEqual(self.birch.rt, "rt-1")

    def test_clocks_that_are_off_change_nothing(self):
        self.all_have(sign_in("rt-0", 3600))
        good = sign_in("rt-1", 60, clock=-7200)              # renewed by a machine two hours behind
        self.ash.write(good)
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-1"] * 3)
        self.oak.write(sign_in("rt-0", 3600))
        self.assertTrue(self.oak.box.codex_fetch())
        self.assertEqual(self.oak.rt, "rt-1")
        self.birch.write(sign_in("rt-0", 3600, clock=7200))  # and an old one by a machine ahead
        self.birch.box.codex_changed()
        self.assertEqual(self.ash.rt, "rt-1")

    def test_equal_or_unknown_issue_times_replace_nothing(self):
        now = int(time.time())
        with mock.patch.object(time, "time", return_value=now):
            a, b = sign_in("rt-a", 60), sign_in("rt-b", 60, clock=300)
        d = json.loads(b)
        d["tokens"]["access_token"] = "unreadable"
        for other in (b, json.dumps(d)):
            for first, second in ((a, other), (other, a)):
                self.ash.write(first)
                self.birch.write(second)
                self.ash.box.codex_changed()
                self.birch.box.codex_changed()
                self.assertEqual((self.ash.box.account_read("codex"), self.birch.box.account_read("codex")), (first, second))

    def test_an_older_treehouse_gets_only_what_is_surely_newer(self):
        self.oak.old = True
        self.all_have(sign_in("rt-0", 3600))
        self.oak.write(sign_in("rt-1", 60, clock=-7200))     # the good one; its clock says it is the older
        self.ash.box.codex_changed()
        self.assertEqual(self.oak.rt, "rt-1")
        self.all_have(sign_in("rt-0", 3600))
        self.ash.write(sign_in("rt-1"))
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-1"] * 3)           # it had what this machine had before

    def test_signed_out_on_purpose_stays_signed_out(self):
        for case in ("five minutes ahead", "before the first tick"):
            with self.subTest(case):
                self.setUp()
                for m in self.all:
                    m.write(sign_in("rt-0", 60, clock=300))
                self.oak.box.codex_observe()                 # the launcher does this before `codex logout`
                os.unlink(self.oak.box.CODEX_AUTH)
                self.ash.box.account_push(["birchbox", "oakbox"], keys=("codex",))
                self.assertTrue(self.oak.box.account_put({"key": "codex", "group": "", "sure": True, "text": self.ash.box.account_read("codex"),
                                                          "age": self.ash.box.account_age("codex")})["kept"])
                self.assertFalse(self.oak.box.codex_fetch())
                self.assertEqual(self.oak.rt, "")
                self.ash.write(sign_in("rt-new"))            # a later sign-in counts again
                self.ash.box.codex_changed()
                self.assertEqual(self.rts(), ["rt-new"] * 3)
        self.assertTrue(self.birch.box.portal_logout("codex")["ok"])     # `box login codex --logout`: out of the group
        self.ash.write(sign_in("rt-newer", -4))
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-newer", "", "rt-newer"])
        self.assertEqual(self.birch.box.set_account_group("codex", ""), "")  # back by choice: what the group has, at once
        self.ash.box.account_push(["birchbox"], keys=("codex",))
        self.assertEqual(self.birch.rt, "rt-newer")

    def test_already_used_asks_the_group_before_it_is_called_signed_out(self):
        self.all_have(sign_in("rt-0", 11 * DAY))
        self.ash.renew()                                     # and its message to the others got lost
        self.assertIs(self.oak.box.ask_tool("codex"), True)
        self.assertEqual(self.oak.rt, "rt-1")
        self.assertEqual(self.net.chatgpt.asked, ["rt-0", "rt-0"])
        self.assertEqual(self.oak.box.sign_in_state("codex"), "verified")

    def test_ended_at_chatgpt_for_everyone_says_so_and_stops_asking(self):
        self.ready(sign_in("rt-0", 11 * DAY - 7 * 3600, life=11 * DAY))
        self.net.chatgpt.good = set()
        with mock.patch.object(self.ash.box, "codex_dead", return_value=True):
            self.ash.box.codex_pass()
        self.assertEqual(self.ash.box.account_groups("codex")["ashbox"]["state"], "rejected")
        self.ash.box.codex_pass()
        self.assertEqual(self.net.chatgpt.asked, ["rt-0"])
        self.birch.write(sign_in("rt-new"))                  # signed in again on another one
        self.birch.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-new"] * 3)
        self.assertEqual(self.ash.box.sign_in_state("codex"), "saved")

    def test_a_start_waits_two_seconds_at_most_and_never_renews(self):
        self.all_have(sign_in("rt-0", 11 * DAY))
        t = time.monotonic()
        self.oak.box.codex_start()                           # the unit has everything to do with slow machines
        self.assertLess(time.monotonic() - t, 2.6)
        self.assertEqual(self.oak.started, [("start", "--no-block", "treehouse-codex-sign-in-renew.service")])
        self.assertEqual(self.net.calls, [])
        self.assertGreater(int(self.oak.box.fed_read(self.oak.box.CODEX_DUE)), time.time() + 50)
        for m in self.all:
            m.box.codex_pass()
        self.assertEqual(self.net.chatgpt.asked, [])         # Codex may be at it this very moment
        self.ash.write(sign_in("rt-1"))
        self.oak.box.sctl = lambda *a, **k: self.oak.box.codex_pass()
        self.oak.box.codex_start()
        self.assertEqual(self.oak.rt, "rt-1")

    def test_a_copy_waits_while_codex_saves(self):
        self.ash.write(sign_in("rt-0", DAY))
        before = self.ash.box.file_version(self.ash.box.CODEX_AUTH)
        code = "import fcntl,sys;f=open(sys.argv[1],'w');fcntl.flock(f,2);print(1,flush=True);sys.stdin.read()"
        p = subprocess.Popen([sys.executable, "-c", code, self.ash.box.CODEX_AUTH + ".lock"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        p.stdout.readline()
        t = threading.Thread(target=self.ash.box.account_write, args=("codex", sign_in("rt-x", 7200), 5, before))
        t.start()
        t.join(0.3)
        self.assertEqual(self.ash.rt, "rt-0")
        self.ash.write(sign_in("rt-1"))                      # Codex holds its lock and saves its own renewal
        p.communicate("")
        t.join(10)
        self.assertEqual(self.ash.rt, "rt-1")

    def test_nothing_secret_leaves_the_file(self):
        self.ready(sign_in("rt-0", NEAR))
        self.ash.box.codex_pass()
        self.assertEqual(self.rts(), ["rt-1"] * 3)
        self.assertNotIn("rt-", "".join(c for *_, c in self.net.calls))
        for m in self.all:
            said = json.dumps(m.box.accounts_info())
            for name in os.listdir(os.path.join(m.home, ".sharedbox")):
                said += m.box.fed_read(os.path.join(m.home, ".sharedbox", name))
            for secret in ("rt-", "acc-ada", "ada@", jwt(sub="ada")[:20]):
                self.assertNotIn(secret, said)


class OwnProcess(unittest.TestCase):
    def test_a_renewal_outlives_whoever_waits_for_it(self):
        """A Codex that has used the token up and saves the new one only after the deadline, and has more to say than fits a pipe."""
        m = Machine("ashbox", None)
        self.addCleanup(shutil.rmtree, m.home, True)
        m.write(sign_in("rt-0", NEAR))
        with open(os.path.join(m.home, "new"), "w") as f:
            f.write(sign_in("rt-1"))
        os.makedirs(os.path.join(m.home, ".local", "bin"))
        path = os.path.join(m.home, ".local", "bin", "codex")
        with open(path, "w") as f:
            f.write('#!/bin/sh\nread a; read b; read c\nsleep 1.5\nhead -c 200000 /dev/zero | tr "\\0" "x"\n'
                    'echo\ncp ~/new "$CODEX_HOME/n" && mv "$CODEX_HOME/n" "$CODEX_HOME/auth.json"\n')
        os.chmod(path, 0o755)
        with mock.patch.dict(os.environ, HOME=m.home), m.real_server(0.3) as (send, answers):
            send({"id": 3, "method": "account/read", "params": {"refreshToken": True}})
            self.assertEqual(list(answers), [])
        for _ in range(100):
            if m.rt == "rt-1":
                break
            time.sleep(0.1)
        self.assertEqual(m.rt, "rt-1")


class Watch(unittest.TestCase):
    def test_the_units_are_written_once_and_a_stopped_one_starts_again(self):
        d = tempfile.mkdtemp(prefix="sbunits-")
        self.addCleanup(shutil.rmtree, d, True)
        box, calls, state = sbtestenv.load_box(), [], mock.Mock(returncode=0)
        with mock.patch.object(box, "UNIT_DIR", os.path.join(d, "user")), \
                mock.patch.object(box, "sctl", lambda *a, **k: calls.append(a[0]) or state):
            box.codex_watch()
            box.codex_watch()
            self.assertEqual(calls, ["daemon-reload", "reset-failed", "enable", "is-active"])
            state.returncode = 3
            box.codex_watch()
        self.assertEqual(calls[-3:], ["is-active", "reset-failed", "enable"])


class Launcher(unittest.TestCase):
    """What codex's launcher does before it starts Codex."""
    slow = ""

    def asks(self, due, *args, **env):
        d = tempfile.mkdtemp(prefix="sbshim-")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, ".sharedbox"))
        if due is not None:
            with open(os.path.join(d, ".sharedbox", "codex-due"), "w") as f:
                f.write(f"{int(time.time()) + due}\n")
        with open(os.path.join(d, "box"), "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "$HOME/asked"\necho noise\n' + self.slow)
        os.chmod(os.path.join(d, "box"), 0o755)
        text = tools.shim_text({}, "@openai/codex", "codex")
        text = text[:text.index("exec ")] + 'echo "started $*"\n'
        r = subprocess.run(["sh", "-c", text, "codex", *args], env={"HOME": d, "PATH": d + ":" + os.environ["PATH"], **env},
                           capture_output=True, text=True)
        self.assertEqual((r.stdout, r.stderr), (f"started {' '.join(args)}\n", ""))
        try:
            with open(os.path.join(d, "asked")) as f:
                return f.read().split()[1]
        except FileNotFoundError:
            return None

    def test_only_an_old_shared_copy_asks_first(self):
        self.assertEqual(self.asks(-5, "app-server"), "account-fresh")
        self.assertEqual(self.asks(-5, "app-server", CODEX_HOME=""), "account-fresh")
        self.assertIsNone(self.asks(500, "app-server"))
        self.assertIsNone(self.asks(None, "app-server"))
        self.assertIsNone(self.asks(-5, "app-server", CODEX_HOME="/elsewhere"))
        self.assertIsNone(self.asks(-5, "app-server", TREEHOUSE_CODEX_CHECKED="1"))

    def test_a_sign_out_is_noted_first(self):
        self.assertEqual(self.asks(None, "logout"), "account-noted")
        self.assertEqual(self.asks(-5, "-c", "x=1", "login"), "account-noted")

    def test_a_box_that_hangs_holds_a_start_up_for_three_seconds(self):
        self.slow, t = "exec sleep 20\n", time.monotonic()
        self.assertEqual(self.asks(-5, "app-server"), "account-fresh")
        self.assertLess(time.monotonic() - t, 4.5)


if __name__ == "__main__":
    unittest.main()
