"""A saved sign-in that no longer works must not block a new one: `box _portal login-start` (which `box boxes login`
runs on the other machine) asks the tool itself, and only a clear "no" counts. Stand-ins for claude, codex and gh
answer the way the real ones do; no network, nobody is signed in or out.
    python3 -m unittest tests.test_dead_sign_in -v"""

import glob
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
TMP = tempfile.mkdtemp(prefix="sbdead-")
_home, os.environ["HOME"] = os.environ.get("HOME"), TMP
box = sbtestenv.load_box()
if _home is not None:
    os.environ["HOME"] = _home

TOKEN = "sk-ant-oat01-" + "a" * 90
CREDS = os.path.join(TMP, ".claude", ".credentials.json")
CODEX = '''while read -r line; do case $line in *'"id": 3'*) echo '{"id":3,"result":{"account":{"type":"chatgpt"}}}';; *'"id": 2'*) echo '{"id":2,%s}';; *'"id": 1'*) echo '{"id":1,"result":{}}';; esac; done'''
GH_401 = "echo '  - Error: HTTP 401: Bad credentials (https://api.github.com/)' >&2; exit 1"
GH_OFFLINE = "echo '  - The token is invalid. - Error: Get \"https://api.github.com/\": connection refused' >&2; exit 1"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def codex(answer):
    return CODEX % answer


def claude_says(**result):
    return f"echo '{json.dumps(result)}'"


# key: (saved file, the tool saying "dead", the tool working, the tool unable to tell)
TOOLS = {
    "claude": (box.CLAUDE_TOKEN,
               claude_says(is_error=True, api_error_status=401, result="Failed to authenticate.") + "; exit 1",
               claude_says(is_error=False, api_error_status=None, result="ok"),
               claude_says(is_error=True, api_error_status=529, result="Overloaded") + "; exit 1"),
    "codex": (box.CODEX_AUTH,
              codex('"error":{"message":"failed to fetch codex rate limits: GET usage failed: 401 Unauthorized"}'),
              codex('"result":{"rateLimits":{}}'),
              codex('"error":{"message":"failed to fetch codex rate limits: error sending request"}')),
    "gh": (box.GH_HOSTS, GH_401, "echo 'Logged in to github.com account alice'", GH_OFFLINE),
}


class LoginStarted(Exception):
    pass


class DeadSignIn(unittest.TestCase):
    def setUp(self):
        self.bin = os.path.join(TMP, ".local", "bin")
        os.makedirs(self.bin, exist_ok=True)
        for f in [t[0] for t in TOOLS.values()] + [CREDS, box.SIGNED_OUT]:
            if os.path.exists(f):
                os.unlink(f)
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"):
            p = mock.patch.dict(os.environ)
            p.start()
            self.addCleanup(p.stop)
            os.environ.pop(name, None)
        # never this machine's real one
        for name, value in (("gh_finish", lambda: None), ("tmux", self.tmux), ("CLAUDE_SHIM", os.path.join(TMP, "no-shim"))):
            p = mock.patch.object(box, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(box.shutil, "which", lambda name, **k: "/bin/true")
        p.start()
        self.addCleanup(p.stop)

    def tmux(self, *args):
        if args[0] == "kill-session":     # the first thing a new sign-in does
            raise LoginStarted
        return mock.Mock(returncode=1, stdout="")

    def fake(self, key, script):
        path = os.path.join(self.bin, key)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)

    def save(self, path, text=TOKEN):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def test_explicit_checks_confirm_or_reject_only_the_saved_file(self):
        self.save(box.CODEX_AUTH)
        self.assertEqual(box.sign_in_state("codex"), "saved")
        self.fake("codex", codex('"result":{"rateLimits":{}}'))
        self.assertTrue(box.portal_login_wait("codex", 1)["done"])
        self.assertEqual(box.sign_in_state("codex"), "verified")
        for reason in ("401 expired", "refresh_token_reused", "Your refresh token was already used"):
            self.fake("codex", codex('"error":{"message":"' + reason + '"}'))
            with mock.patch.dict(os.environ, OPENAI_API_KEY="different", CODEX_API_KEY="other"):
                self.assertFalse(box.portal_login_wait("codex", 1)["ok"])
                self.assertFalse(box.portal_logged_in("codex"))
                self.assertEqual(box.accounts_info()["accounts"]["codex"]["state"], "rejected")
            self.fake("codex", "exit 1")
            self.assertFalse(box.portal_login_wait("codex", 1)["ok"])
            self.assertEqual(box.sign_in_state("codex"), "rejected")
        self.save(box.CODEX_AUTH, "replacement")
        self.assertEqual(box.sign_in_state("codex"), "saved")
        self.fake("codex", """while read -r line; do case $line in *'"refreshToken": false'*)
            echo '{"id":3,"result":{"account":null,"requiresOpenaiAuth":true}}';; esac; done""")
        self.assertFalse(box.portal_login_wait("codex", 1)["ok"])
        self.assertEqual(box.sign_in_state("codex"), "rejected")

    def test_a_copy_that_does_not_know_the_shared_token(self):
        """The token worked, so the check said "signed in", while `claude` started the account's own copy: "Not logged in"."""
        shim, first = os.path.join(TMP, "shim"), os.path.join(self.bin, "claude")
        self.addCleanup(lambda: os.path.lexists(first) and os.unlink(first))

        def machines(script):
            with open(shim, "w") as f:
                f.write("#!/bin/sh\n" + script + "\n")
            os.chmod(shim, 0o755)
        works = claude_says(is_error=False, api_error_status=None, result="ok")
        machines(works)
        self.save(box.CLAUDE_TOKEN)
        self.fake("claude", "exit 1")       # it doesn't get to judge the token
        with mock.patch.object(box, "CLAUDE_SHIM", shim):
            r = box.portal_login_wait("claude", 1)
            self.assertEqual((r["ok"], r["state"]), (False, "other-copy"))
            self.assertIn("box login claude --fix", r["error"])
            self.assertEqual(box.sign_in_state("claude"), "saved")
            box.account_tick()                                          # never by itself
            for broken in ("exit 127", claude_says(is_error=True, api_error_status=401, result="no") + "; exit 1"):
                machines(broken)
                self.assertFalse(box.claude_use_machines()["ok"])       # the machine's own doesn't work: nothing changes
            self.assertFalse(os.path.islink(first))
            self.fake("claude", works)
            self.save(CREDS, json.dumps({"claudeAiOauth": {"accessToken": "a"}}))    # signed in by itself: a choice
            self.assertTrue(box.portal_login_wait("claude", 1)["done"])
            self.save(CREDS, json.dumps({"mcpOAuth": {}}))
            machines("echo ' ' >> " + box.CLAUDE_TOKEN + "; " + works)      # another sign-in arrives while it is asked
            self.assertFalse(box.claude_use_machines()["ok"])
            self.assertFalse(os.path.islink(first))
            self.save(box.CLAUDE_TOKEN)
            machines(works)
            with open(first, "a") as f:
                f.write("# my own wrapper\n")
            said = []
            both = [threading.Thread(target=lambda: said.append(box.claude_use_machines())) for _ in range(2)]
            for t in both:
                t.start()
            for t in both:
                t.join(60)
            self.assertTrue(all(r["ok"] for r in said), said)
            self.assertEqual(os.path.realpath(first), os.path.realpath(shim))
            kept = glob.glob(os.path.join(self.bin, "claude.before-treehouse-*", "claude"))
            self.assertEqual(len(kept), 1)
            self.assertEqual(box.sign_in_state("claude"), "verified")       # and not refused any more, as it was before
            with open(kept[0]) as f:
                self.assertIn("my own wrapper", f.read())
            self.assertIn("Nothing to do", box.claude_use_machines()["message"])

    def test_codex_that_ends_at_once_says_nothing_about_the_sign_in(self):
        self.save(box.CODEX_AUTH)
        gone = mock.Mock(pid=0)
        gone.stdin.write.side_effect = BrokenPipeError
        with mock.patch.object(box.subprocess, "Popen", return_value=gone), mock.patch.object(box.os, "killpg", side_effect=ProcessLookupError):
            self.assertIsNone(box.codex_dead())

    def test_check_racing_a_replacement_stays_unverified(self):
        self.save(box.CODEX_AUTH)
        def changed():
            self.save(box.CODEX_AUTH, "different")
            return True
        with mock.patch.object(box, "codex_dead", changed):
            self.assertFalse(box.portal_login_wait("codex", 1)["ok"])
            self.assertEqual(box.sign_in_state("codex"), "saved")

    def test_rejected_claude_token_beats_an_old_console_file(self):
        self.save(box.CLAUDE_TOKEN)
        self.save(CREDS, json.dumps({"claudeAiOauth": {"accessToken": "a"}}))
        self.fake("claude", claude_says(is_error=True, result="Not logged in") + "; exit 1")
        self.assertFalse(box.portal_login_wait("claude", 1)["ok"])
        self.assertFalse(box.portal_logged_in("claude"))
        self.assertEqual(box.sign_in_state("claude"), "rejected")

    def test_a_dead_one_gets_a_new_sign_in(self):
        for key, (path, dead, works, _) in TOOLS.items():
            with self.subTest(key):
                self.save(path)
                self.assertTrue(box.portal_logged_in(key))    # nobody asked the tool yet: the file decides
                self.fake(key, dead)
                with self.assertRaises(LoginStarted):
                    box.portal_login_start(key)
                self.assertFalse(box.portal_logged_in(key))   # so waiting for the new one doesn't end at once
                self.save(path, TOKEN + "new")
                self.assertTrue(box.portal_logged_in(key))
                self.fake(key, works)
                self.save(path)
                self.assertTrue(box.portal_login_start(key).get("done"))

    def test_a_tool_that_cannot_tell_changes_nothing(self):
        for key, (path, _, _, unsure) in TOOLS.items():
            with self.subTest(key):
                self.save(path)
                self.fake(key, unsure)
                self.assertTrue(box.portal_login_start(key).get("done"))

    def test_a_tool_that_hangs_is_left_after_the_limit(self):
        with mock.patch.object(box, "ASK_LIMIT", 0.3):
            for key, (path, *_) in TOOLS.items():
                with self.subTest(key):
                    self.save(path)
                    self.fake(key, "exec sleep 30")
                    t = time.time()
                    self.assertTrue(box.portal_login_start(key).get("done"))
                    self.assertLess(time.time() - t, 5)

    def test_the_saved_claude_token_is_asked_about_not_the_agents_own(self):
        self.save(box.CLAUDE_TOKEN)
        os.environ.update(ANTHROPIC_API_KEY="mine", CLAUDE_CODE_OAUTH_TOKEN="mine")
        seen = os.path.join(TMP, "seen")
        self.fake("claude", f'echo "$ANTHROPIC_API_KEY,$CLAUDE_CODE_OAUTH_TOKEN" > {seen}')
        box.portal_logged_in("claude", fresh=True)
        with open(seen) as f:
            self.assertEqual(f.read().strip(), "," + TOKEN)

    def test_an_ordinary_claude_sign_in(self):
        self.save(CREDS, json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}))
        self.assertTrue(box.portal_logged_in("claude"))
        self.fake("claude", '[ "$1 $2" = "auth status" ] && echo \'{"loggedIn": false}\'; exit 1')
        self.assertFalse(box.portal_logged_in("claude", fresh=True))
        # what Claude Code leaves behind when it finds its sign-in dead: seen without starting anything
        self.fake("claude", "exit 1")
        self.save(CREDS, json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}}))
        self.assertFalse(box.portal_logged_in("claude"))


if __name__ == "__main__":
    unittest.main()
