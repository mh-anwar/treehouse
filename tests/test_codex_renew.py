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
        self.name, self.net, self.up, self.old = name, net, True, False
        self.home = tempfile.mkdtemp(prefix=f"sbrenew-{name}-")
        home, os.environ["HOME"] = os.environ.get("HOME"), self.home
        try:
            self.box = sbtestenv.load_box()
        finally:
            os.environ["HOME"] = home
        b = self.box
        b.me_box = lambda: name
        b.fed_nudge = lambda: None
        b.codex_watch = lambda: None
        b.fed_peers = lambda: {m: "" for m in net.m if m != name}
        b.fed_send_json = self.send
        b._codex_server = self.codex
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
        if not (self.up and to.up):
            return {"ok": False, "error": "no answer"}
        self.net.calls.append((self.name, peer, cmd))
        act, *args = cmd.split()[2:]
        if act == "accounts-info":
            info = to.box.accounts_info()
            if to.old:
                info["accounts"]["codex"].pop("renewing")
            return info
        if act == "account-put":
            return to.box.account_put(json.loads(input_text))
        if act == "account-push":
            to.box.account_push([args[1]] if len(args) > 1 else sorted(to.box.fed_peers()), keys=("codex",))
            return {"ok": True}
        return {"ok": False, "error": "unknown action"}


class Net:
    def __init__(self, *names):
        self.m, self.calls, self.chatgpt = {}, [], ChatGPT()
        for n in names:
            self.m[n] = Machine(n, self)


class Renewing(unittest.TestCase):
    def setUp(self):
        self.net = Net("ashbox", "birchbox", "oakbox")
        self.ash, self.birch, self.oak = self.net.m.values()
        for m in self.net.m.values():
            self.addCleanup(shutil.rmtree, m.home, True)
        for p in (mock.patch.object(self.ash.box.sb, "boxes", return_value=dict.fromkeys(self.net.m, "")),
                  mock.patch.object(self.ash.box.time, "sleep", lambda s, real=time.sleep: real(min(s, 0.02)))):
            p.start()
            self.addCleanup(p.stop)

    def all_have(self, text, *machines):
        for m in machines or self.net.m.values():
            m.write(text)

    def rts(self):
        return [m.rt for m in self.net.m.values()]

    def test_one_machine_renews_long_before_the_end_and_all_have_it_at_once(self):
        self.all_have(sign_in("rt-0", 8 * DAY))
        for m in self.net.m.values():
            m.box.codex_fresh()
        self.assertEqual(self.net.chatgpt.asked, [])         # two days left: nothing to do, nobody asked
        self.assertEqual(self.net.calls, [])
        self.all_have(sign_in("rt-0", 9 * DAY + 60))
        self.oak.box.codex_fresh()
        self.birch.box.codex_fresh()
        self.assertEqual(self.net.chatgpt.asked, [])         # not their turn
        self.ash.box.codex_fresh()
        self.assertEqual(self.rts(), ["rt-1"] * 3)
        for m in self.net.m.values():
            m.box.codex_fresh()
        self.assertEqual(self.net.chatgpt.asked, ["rt-0"])

    def test_the_next_one_renews_when_the_first_is_away_old_or_cannot(self):
        for case in ("away", "old", "cannot"):
            with self.subTest(case):
                self.setUp()
                self.ash.up, self.ash.old = case != "away", case == "old"
                self.all_have(sign_in("rt-0", 9 * DAY + 60))
                self.birch.box.codex_fresh()
                if case == "cannot":
                    self.assertEqual(self.net.chatgpt.asked, [])
                    self.all_have(sign_in("rt-0", 9 * DAY + DAY // 3))
                    self.birch.box.codex_fresh()
                self.assertEqual(self.birch.rt, "rt-1")
                self.assertEqual(self.oak.rt, "rt-1")
                self.assertEqual(self.ash.rt, "rt-0" if case == "away" else "rt-1")

    def test_all_starting_at_the_same_moment_with_a_copy_that_ran_out(self):
        self.all_have(sign_in("rt-0", 11 * DAY))
        ts = [threading.Thread(target=m.box.codex_fresh, args=(True,)) for m in self.net.m.values()]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(self.net.chatgpt.asked, ["rt-0"])
        self.assertEqual(self.rts(), ["rt-1"] * 3)

    def test_back_from_sleep_a_start_takes_the_newer_one_instead_of_using_the_old(self):
        self.all_have(sign_in("rt-0", 9 * DAY + 60))
        self.oak.up = False
        self.ash.box.codex_fresh()
        self.assertEqual(self.rts(), ["rt-1", "rt-1", "rt-0"])
        self.oak.write(sign_in("rt-0", 11 * DAY))
        self.oak.up = True
        self.oak.box.codex_fresh(starting=True)
        self.assertEqual(self.oak.rt, "rt-1")
        self.assertEqual(self.net.chatgpt.asked, ["rt-0"])
        self.assertGreater(int(self.oak.box.fed_read(self.oak.box.CODEX_DUE)), time.time() + 9 * DAY)

    def test_already_used_asks_the_group_before_it_is_called_signed_out(self):
        self.all_have(sign_in("rt-0", 11 * DAY))
        self.ash.renew()                                     # and its message to the others got lost
        self.assertIs(self.oak.box.ask_tool("codex"), True)
        self.assertEqual(self.oak.rt, "rt-1")
        self.assertEqual(self.net.chatgpt.asked, ["rt-0", "rt-0"])
        self.assertEqual(self.oak.box.sign_in_state("codex"), "verified")

    def test_ended_at_chatgpt_for_everyone_says_so_and_stops_asking(self):
        self.all_have(sign_in("rt-0", 9 * DAY + DAY - 60))
        self.net.chatgpt.good = set()
        self.ash.box.codex_fresh()
        self.assertEqual(self.ash.box.sign_in_state("codex"), "rejected")
        self.assertEqual(self.ash.box.account_groups("codex")["ashbox"]["state"], "rejected")
        n = len(self.net.chatgpt.asked)
        self.ash.box.codex_fresh()
        self.assertEqual(len(self.net.chatgpt.asked), n)
        self.birch.write(sign_in("rt-new"))                  # signed in again on another one
        self.birch.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-new"] * 3)
        self.assertEqual(self.ash.box.sign_in_state("codex"), "saved")

    def test_alone_or_offline_codex_renews_by_itself(self):
        self.all_have(sign_in("rt-0", 9 * DAY + 60))
        self.ash.up = False
        self.ash.box.codex_fresh()
        self.assertEqual(self.net.chatgpt.asked, [])
        self.assertFalse(os.path.exists(self.ash.box.CODEX_CLAIM))

    def test_a_renewal_that_fails_is_not_repeated_every_ten_minutes(self):
        self.all_have(sign_in("rt-0", 9 * DAY + 60))
        with mock.patch.object(self.ash.box, "_codex_renew", return_value=False) as renew:
            self.ash.box.codex_fresh()
            self.ash.box.codex_fresh()
            renew.assert_called_once()
        self.assertEqual(self.ash.box.sign_in_state("codex"), "verified")    # only no connection: it still works

    def test_two_groups_and_another_account_stay_apart(self):
        self.all_have(sign_in("rt-0", 9 * DAY + 60), self.ash, self.birch)
        self.birch.box.set_account_group("codex", "work")
        self.oak.write(sign_in("rt-b", 60, who="bob"))       # in the shared group since before, another account
        self.ash.box.codex_fresh()
        self.assertEqual(self.rts(), ["rt-1", "rt-0", "rt-b"])    # a newer sign-in of somebody else doesn't stop the renewal
        self.assertFalse(self.birch.box.codex_fetch())

    def test_an_older_file_never_replaces_a_newer_one(self):
        new, old = sign_in("rt-1", 60, clock=-7200), sign_in("rt-0", 3600)
        self.ash.write(new)                                  # renewed there with a clock two hours behind
        req = {"key": "codex", "group": "", "text": old, "age": self.ash.box._codex_refresh(old)}
        self.assertGreater(req["age"], self.ash.box.account_age("codex"))
        self.assertTrue(self.ash.box.account_put(req)["kept"])
        self.assertEqual(self.ash.rt, "rt-1")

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

    def test_signed_out_on_purpose_stays_signed_out(self):
        self.all_have(sign_in("rt-0", DAY))
        for m in self.net.m.values():
            m.box.codex_changed()
        os.unlink(self.oak.box.CODEX_AUTH)                   # `codex logout`
        self.ash.box.account_push(["birchbox", "oakbox"], keys=("codex",))
        self.assertFalse(self.oak.box.codex_fetch())
        self.assertEqual(self.oak.rt, "")
        self.ash.write(sign_in("rt-new", -2))                # a new sign-in counts again
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-new"] * 3)
        self.birch.box.portal_logout("codex")                # `box login codex --logout`: out of the group
        self.ash.write(sign_in("rt-newer", -4))
        self.ash.box.codex_changed()
        self.assertEqual(self.rts(), ["rt-newer", "", "rt-newer"])
        self.birch.box.set_account_group("codex", "")        # and back in by choice: what the group has, at once
        self.ash.box.account_push(["birchbox"], keys=("codex",))
        self.assertEqual(self.birch.rt, "rt-newer")

    def test_nothing_secret_leaves_the_file(self):
        self.all_have(sign_in("rt-0", 11 * DAY))
        self.ash.box.codex_fresh(starting=True)
        self.assertNotIn("rt-", "".join(c for *_, c in self.net.calls))
        for m in self.net.m.values():
            for name in os.listdir(os.path.join(m.home, ".sharedbox")):
                self.assertNotIn("rt-", m.box.fed_read(os.path.join(m.home, ".sharedbox", name)))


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

    def asks(self, due, *args, **env):
        d = tempfile.mkdtemp(prefix="sbshim-")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, ".sharedbox"))
        if due is not None:
            with open(os.path.join(d, ".sharedbox", "codex-due"), "w") as f:
                f.write(f"{int(time.time()) + due}\n")
        with open(os.path.join(d, "box"), "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "$HOME/asked"\necho noise\n')
        os.chmod(os.path.join(d, "box"), 0o755)
        text = tools.shim_text({}, "@openai/codex", "codex")
        text = text[:text.index("exec ")] + 'echo "started $*"\n'
        r = subprocess.run(["sh", "-c", text, "codex", *args], env={"HOME": d, "PATH": d + ":" + os.environ["PATH"], **env},
                           capture_output=True, text=True)
        self.assertEqual((r.stdout, r.stderr), (f"started {' '.join(args)}\n", ""))
        return os.path.exists(os.path.join(d, "asked"))

    def test_only_an_old_shared_copy_asks_first(self):
        self.assertTrue(self.asks(-5, "app-server"))
        self.assertTrue(self.asks(-5, "app-server", CODEX_HOME=""))
        self.assertFalse(self.asks(500, "app-server"))
        self.assertFalse(self.asks(None, "app-server"))
        self.assertFalse(self.asks(-5, "login"))
        self.assertFalse(self.asks(-5, "app-server", CODEX_HOME="/elsewhere"))
        self.assertFalse(self.asks(-5, "app-server", TREEHOUSE_CODEX_CHECKED="1"))


if __name__ == "__main__":
    unittest.main()
