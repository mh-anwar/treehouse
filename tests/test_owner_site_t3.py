"""OWNER_SITE_T3: the public site opens another T3 of the owner account.
    python3 -m unittest tests.test_owner_site_t3 -v"""

import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402

admin = sbtestenv.load_admin()
import sbadminportal  # noqa: E402
import sbcommon as sb  # noqa: E402


class OwnerSiteT3(unittest.TestCase):
    def test_which_t3(self):
        for own, site, want in (("3773", "", (3773, None)), ("3773", "3775 /home/old/", (3775, "/home/old")),
                                ("", "3775 /home/old", (None, None)),            # the site has no T3 for the owner
                                ("3773", "3775", (3773, None)), ("3773", "99999 /home/old", (3773, None)),
                                ("3773", "3775 old", (3773, None))):
            self.assertEqual(sb.owner_site_t3({"OWNER_T3_PORT": own, "OWNER_SITE_T3": site}), want, (own, site))

    def pair(self, site, home):
        """The command a sign-in runs, the address it wakes first, and the answer."""
        ran, asked = [], []
        me = pwd.getpwuid(os.getuid())
        pw = pwd.struct_passwd((me.pw_name, "x", me.pw_uid, me.pw_gid, "", home, "/bin/sh"))
        opener = mock.Mock(open=lambda url, timeout: (asked.append(url), mock.MagicMock())[1])
        cfg = {"OWNER_T3_PORT": "3773", "OWNER_SITE_T3": site, "GATE_BACKEND_HOST": "127.0.0.1"}

        def as_user(_pw, cmd, **_kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "Pairing URL: http://x/pair#token=t\n", "")
        with mock.patch.multiple(sbadminportal, cf_mode=lambda c: True, cf_email=lambda c, j: "o@x.io", owner_t3_user=lambda c: pw,
                                 as_user=as_user), \
                mock.patch.multiple(sb, owner_emails=lambda c: ["o@x.io"], log_event=lambda *a, **k: None), \
                mock.patch.object(sbadminportal.urllib.request, "build_opener", lambda *a: opener):
            out = sbadminportal.handle_owner_pair(cfg, "r", {"cf_jwt": "j"})
        return ran, asked, out

    def test_the_sign_in_is_made_in_the_t3_the_site_opens(self):
        with tempfile.TemporaryDirectory() as t:
            t = os.path.realpath(t)
            home, old = os.path.join(t, "me"), os.path.join(t, "old")
            for h in (home, old):
                os.makedirs(os.path.join(h, ".t3/runtime/versions/1"))
                open(os.path.join(h, ".t3/runtime/versions/1/t3"), "w").close()
            ran, asked, out = self.pair("", home)
            self.assertEqual((ran[0][0], "--base-dir" in ran[0], asked), (home + "/.t3/runtime/versions/1/t3", False,
                             ["http://127.0.0.1:3773/api/auth/session"]))
            ran, asked, out = self.pair("3775 " + old, home)
            self.assertEqual((ran[0][0], ran[0][-2:], asked, out["ok"]), (old + "/.t3/runtime/versions/1/t3",
                             ["--base-dir", old + "/.t3"], ["http://127.0.0.1:3775/api/auth/session"], True))
            os.symlink(old, os.path.join(t, "link"))
            for bad in (os.path.join(t, "link"), "/etc", "/nowhere"):       # a link, somebody else's, missing: no sign-in at all
                if os.getuid() or bad != "/etc":
                    ran, asked, out = self.pair("3775 " + bad, home)
                    self.assertEqual((ran, out["ok"]), ([], False), bad)


@unittest.skipUnless(shutil.which("openssl"), "openssl makes the test key")
class OnlyTheOwnerIsPaired(unittest.TestCase):
    """A pairing for the owner T3 is made by root alone, for a sign-in to the site whose signature it checks itself: not for a
    friend, and not for a request that reached the page or root without passing Cloudflare and the front door."""

    def test_a_pairing_needs_the_owner_s_own_signed_sign_in(self):
        import test_access
        t = test_access.Verify
        t.setUpClass()
        self.addCleanup(t.tearDownClass)
        t = t()
        good = t.token(email="owner@x.io")
        head, claims, sig = good.split(".")
        friend = t.token(email="friend@x.io")
        ran = []

        def as_user(_pw, cmd, **_kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "Pairing URL: http://x/pair#token=t\n", "")
        me = pwd.getpwuid(os.getuid())
        cfg = {"OWNER_T3_PORT": "3773", "GATE_BACKEND_HOST": "127.0.0.1", "PUBLIC_MODE": "cloudflare", "CF_OWNER_EMAILS": "owner@x.io"}
        with mock.patch.dict(sbadminportal.cf_email.__globals__, _verifier=t.verifier()), \
                mock.patch.multiple(sbadminportal, cf_mode=lambda c: True, owner_t3_user=lambda c: me, as_user=as_user), \
                mock.patch.object(sb, "log_event", lambda *a, **k: None), \
                mock.patch.object(sbadminportal.urllib.request, "build_opener", lambda *a: mock.MagicMock()):
            def ask(**req):
                return sbadminportal.handle_owner_pair(cfg, "r", req)
            for what, req in (("a friend's own sign-in", {"cf_jwt": friend}),
                              ("a friend who says to be the owner", {"cf_jwt": friend, "email": "owner@x.io", "cf_email": "owner@x.io"}),
                              ("the owner account's claims under a friend's signature", {"cf_jwt": ".".join((head, claims, friend.split(".")[2]))}),
                              ("no signature", {"cf_jwt": f"{head}.{claims}."}), ("no sign-in", {}), ("an empty one", {"cf_jwt": ""}),
                              ("only an address", {"cf_jwt": "owner@x.io"}), ("an old one", {"cf_jwt": t.token(email="owner@x.io", exp=1)}),
                              ("one for another site", {"cf_jwt": t.token(email="owner@x.io", aud=["b" * 20])})):
                self.assertEqual((ask(**req).get("ok"), ran), (False, []), what)
            self.assertEqual((ask(cf_jwt=good)["ok"], len(ran)), (True, 1))


if __name__ == "__main__":
    unittest.main()
