"""sbreport: upstream bug reports are scrubbed of personal details, rate-limited, and never sent when off.
    python3 -m unittest tests.test_report"""

import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbreport  # noqa: E402

CFG = {"PUBLIC_URL": "https://box.example.org", "BOXES": "alpha=100.64.1.2 beta=100.64.1.3",
       "CF_OWNER_EMAILS": "owner@example.org"}


class Scrub(unittest.TestCase):
    def test_personal_details_removed(self):
        host = socket.gethostname()
        text = (f"failed on {host} at 100.64.1.2 and fd7a:115c:a1e0::1 for owner@example.org via box.example.org "
                "and laptop.tail1234.ts.net; token=hunter2 ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 "
                "AKIAABCDEFGHIJKLMNOP in /home/someone/proj, beta down; loopback 127.0.0.1 ok")
        out = sbreport.scrub(text, CFG)
        for leaked in (host, "100.64.1.2", "fd7a:115c", "owner@example.org", "box.example.org", "tail1234",
                       "hunter2", "ghp_", "AKIA", "/home/someone", "beta"):
            self.assertNotIn(leaked, out, leaked)
        self.assertIn("127.0.0.1", out)       # not personal
        self.assertIn("token=<secret>", out)  # the key name stays, the value goes

    def test_more_secret_shapes(self):
        for leak, text in (("hunter2hunter2", "client_secret=hunter2hunter2"), ("abcd1234efgh", "GH_TOKEN=abcd1234efgh"),
                           ("shortTok123", "CF_API_TOKEN: shortTok123"), ("pw123456", "SMTP_PASSWORD=pw123456"),
                           ("abcDEF123456789xyz", "Authorization: Bearer abcDEF123456789xyz"),
                           ("s3cr3tpass", "postgres://admin:s3cr3tpass@db:5432/app"),
                           ("admin:", "postgres://admin:s3cr3tpass@db:5432/app"),
                           ("aB3/dE+fG7", "key aB3/dE+fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5zA7bC9= end"),
                           ("eyJhbGci", "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"),
                           ("3c:7c:3f:aa:bb:cc", "link/ether 3c:7c:3f:aa:bb:cc brd"),
                           ("someone/private-repo", "remote: git@github.com:someone/private-repo.git")):
            self.assertNotIn(leak, sbreport.scrub(text, {}), text)
        for kept in ("/usr/lib/python3/dist-packages/apt/progress/base.py", "https://github.com/mh-anwar/treehouse",
                     "/home/<user>/.claude/settings.json"):
            self.assertIn(kept, sbreport.scrub(kept.replace("<user>", "someone"), {}), kept)

    def test_long_lines_scrub_fast(self):
        # nested unbounded name parts took ~26 s on 4000 characters of "token." (hours at 20000)
        line = "token." * 3400 + " GH_TOKEN=abcd1234efgh"
        t = time.monotonic()
        sbreport.KV_SECRET_RE.sub("", line)
        out = sbreport.scrub(line + "\nmail a.b@" + "a." * 10000, {})
        self.assertLess(time.monotonic() - t, 2)
        self.assertNotIn("abcd1234", out)          # cut at a space: no part of the secret left behind
        self.assertIn("characters cut]", out)

    def test_names_in_any_case_and_next_to_separators(self):
        cfg = dict(CFG, BOXES="oakbox=100.64.0.2", PUBLIC_URL="https://Box.Example.net", BRAND="treehouse")
        out = sbreport.scrub("OAKBOX.local oakbox-db oakbox_cache t3-oakbox box.example.NET; the treehouse installer",
                             cfg)
        self.assertNotIn("oakbox", out.lower())
        self.assertNotIn("example", out.lower())
        self.assertIn("the treehouse installer", out)   # the product's own name stays

    def test_title_scrubbed_before_cut(self):
        long = "x" * 90 + " ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"
        title, _ = sbreport.build(long, cfg=CFG)
        self.assertNotIn("ghp_A", title)

    def test_log_tail_attached_and_scrubbed(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("\n".join(f"line {i} owner@example.org" for i in range(200)))
        try:
            _, body = sbreport.build("install failed", log=f.name, cfg=CFG)
        finally:
            os.unlink(f.name)
        self.assertIn("line 199", body)
        self.assertNotIn("line 100 ", body)  # only the last 80 lines
        self.assertNotIn("owner@example.org", body)
        self.assertIn("## Environment", body)


class Sending(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = mock.patch.object(sbreport, "STATE", os.path.join(self.tmp, "s.json"))
        self.state.start()

    def tearDown(self):
        self.state.stop()

    def test_rate_limit_and_dedupe(self):
        self.assertTrue(sbreport.allowed("a")[0])
        sbreport.remember("a", "x")
        self.assertFalse(sbreport.allowed("a")[0])
        for i in range(sbreport.MAX_PER_DAY):
            sbreport.remember(f"t{i}", "x")
        self.assertFalse(sbreport.allowed("new")[0])

    def test_off_never_sends(self):
        with mock.patch.object(sbreport, "conf", return_value={"UPSTREAM_ISSUES": "off"}), \
                mock.patch.object(sbreport, "send") as send:
            sbreport.main(["something broke"])
            send.assert_not_called()

    def test_ask_sends_only_with_send_flag(self):
        with mock.patch.object(sbreport, "conf", return_value={"UPSTREAM_ISSUES": "ask"}), \
                mock.patch.object(sbreport, "send", return_value=("link", "u")) as send:
            sbreport.main(["something broke"])
            send.assert_not_called()
            sbreport.main(["something broke", "--send"])
            send.assert_called_once()

    def test_link_fallback_fits(self):
        with mock.patch.object(sbreport, "gh_ready", return_value=False):
            kind, url = sbreport.send("t", "b" * 50000)
        self.assertEqual(kind, "link")
        self.assertTrue(url.startswith(f"https://github.com/{sbreport.UPSTREAM_REPO}/issues/new?"))
        self.assertLessEqual(len(url), sbreport.URL_MAX + 200)


if __name__ == "__main__":
    unittest.main()
