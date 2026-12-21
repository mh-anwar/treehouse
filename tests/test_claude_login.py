"""`box login claude` on a machine already signed in the ordinary way (~/.claude/.credentials.json): the sign-in still
makes a one-year token, and waits for it after the pasted code instead of ending at once and losing it (the code
works only once). tmux and the login screen are faked; no network."""

import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
TMP = tempfile.mkdtemp(prefix="sbclaude-")
_home, os.environ["HOME"] = os.environ.get("HOME"), TMP

loader = importlib.machinery.SourceFileLoader("box_claude", os.path.join(LIB, "box"))
box = importlib.util.module_from_spec(importlib.util.spec_from_loader("box_claude", loader))
_argv, sys.argv = sys.argv, ["box"]
loader.exec_module(box)
sys.argv = _argv
if _home is not None:
    os.environ["HOME"] = _home

TOKEN = "sk-ant-oat01-" + "a" * 90


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class ClaudeTokenLogin(unittest.TestCase):
    def setUp(self):
        self.screen = "Paste code here if prompted\n>"
        self.session = True
        self.start_cmd = 'sh -c "..." sh claude setup-token'
        self.killed = []
        self.saved = {n: getattr(box, n) for n in ("tmux", "login_screen", "portal_logged_in", "mark_setup_done",
                                                   "fed_nudge", "time")}

        def tmux(*args):
            if args[0] == "kill-session":
                self.killed.append(args)
                self.session = False
            out = self.start_cmd if args[0] == "display-message" and self.session else ""
            return types.SimpleNamespace(returncode=0 if self.session else 1, stdout=out, stderr="")
        box.tmux = tmux
        box.login_screen = lambda key="claude": self.screen
        box.portal_logged_in = lambda key, fresh=False: True  # the ordinary sign-in is there all along
        box.mark_setup_done = lambda key: None
        box.fed_nudge = lambda: None
        clock = [1000.0]
        box.time = types.SimpleNamespace(time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        if os.path.exists(box.CLAUDE_TOKEN):
            os.unlink(box.CLAUDE_TOKEN)

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(box, n, v)

    def test_waits_for_the_token_not_the_old_sign_in(self):
        r = box.portal_login_wait("claude", 3)
        self.assertFalse(r["ok"])
        self.assertEqual(self.killed, [])  # still waiting for the token: the sign-in stays open
        self.screen += "\nYour token: " + TOKEN + "\n"
        r = box.portal_login_wait("claude", 3)
        self.assertTrue(r.get("done"))
        with open(box.CLAUDE_TOKEN) as f:
            self.assertEqual(f.read().strip(), TOKEN)

    def test_a_failed_code_is_not_signed_in(self):
        # setup-token exits on a wrong or expired code; the ordinary sign-in on the machine doesn't make it a success
        self.screen += "\nOAuth error: Invalid code\n[login exited 1]\n"
        r = box.portal_login_wait("claude", 3)
        self.assertFalse(r["ok"])
        self.assertTrue(self.killed)
        self.assertFalse(os.path.exists(box.CLAUDE_TOKEN))

    def test_console_login_ends_when_its_sign_in_is_saved(self):
        # `claude auth login --console` prints no token and may not exit at once: done once the sign-in is there
        self.start_cmd = 'sh -c "..." sh claude auth login --console'
        self.assertTrue(box.portal_login_wait("claude", 3).get("done"))

    def test_check_with_no_sign_in_running_keeps_the_old_answer(self):
        self.session = False
        self.screen = ""
        self.assertTrue(box.portal_login_wait("claude", 1).get("done"))


if __name__ == "__main__":
    unittest.main()
