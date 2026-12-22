"""One vocabulary and one number per fact on the dashboard (lib/sharedbox-web, sbcommon.GLOSSARY):
the glossary doc matches the code, sizes read "9.6 GB", the machine has one name on every part of the page, the
whole-machine line uses the Machines tab's numbers. Stdlib only:  python3 -m unittest discover -s tests -v"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import glossary_doc  # noqa: E402

LIB = sbtestenv.LIB
sys.path.insert(0, LIB)
import sbcommon as sb  # noqa: E402
import sbwebaccount  # noqa: E402
import sbwebcore  # noqa: E402
import sbwebevents  # noqa: E402
import sbwebhtml  # noqa: E402
import sbwebpages  # noqa: E402
import sbwebstats  # noqa: E402


class Glossary(unittest.TestCase):
    def test_doc_matches_code(self):
        with open(os.path.join(glossary_doc.ROOT, "docs", "glossary.md")) as f:
            self.assertEqual(f.read(), glossary_doc.render(), "run: python3 tests/glossary_doc.py")

    def test_glossary_shows_every_word(self):
        g = sbwebpages.glossary_section()
        for term, _ in sb.GLOSSARY:
            self.assertIn(f"<dt>{term}</dt>", g)
        self.assertNotIn("{machine}", g)


class Sizes(unittest.TestCase):
    def test_units(self):
        G, M = 1 << 30, 1 << 20
        cases = {0: "0 MB", 600 * M: "600 MB", int(9.6 * G): "9.6 GB", 40 * G: "40 GB", int(491.8 * G): "492 GB",
                 int(1.4 * 1024 * G): "1.4 TB"}
        for n, want in cases.items():
            self.assertEqual(sb.size_text(n), want)

    def test_web_keeps_number_and_unit_together(self):
        self.assertEqual(sbwebhtml.size(9.6 * (1 << 30)), "9.6\u00a0GB")

    def test_web_never_uses_the_short_units(self):
        self.assertNotIn("sb.human", sbtestenv.web_source())

    def test_cores(self):
        self.assertEqual(sbwebstats.fmt_cores(0.001), "idle")
        self.assertEqual(sbwebstats.fmt_cores(0.4, 8), "0.4 of 8 cores")
        self.assertEqual(sbwebstats.fmt_cores(2.0, 8), "2 of 8 cores")


class OneName(unittest.TestCase):
    def test_header_account_and_machines_agree(self):
        old = (sbwebcore.SELF_IP, list(sbwebcore.BOX_LIST))
        try:
            sbwebcore.SELF_IP = "100.64.0.9"
            sbwebcore.BOX_LIST[:] = [("treebox", "100.64.0.9"), ("other", "100.64.0.8")]
            self.assertEqual(sbwebcore.here_name(), "treebox")
            page = sbwebhtml.page("My dashboard", "", gate=True)
            self.assertIn("· treebox</span>", page)
            acct = sbwebaccount.ai_accounts_section({"box": "mybox", "boxes": {}}, {"claude": {"ok": True}},
                                         sbwebhtml.portal_btn("t", ""), "t", "")
            self.assertIn("treebox", acct)
            self.assertNotIn("mybox", acct)
        finally:
            sbwebcore.SELF_IP, sbwebcore.BOX_LIST[:] = old[0], old[1]

    def test_nav_matches_tab_names(self):
        self.assertNotIn(">Home</a>", sbwebhtml.page("My dashboard", "", gate=True))  # its Home tab is right there
        page = sbwebhtml.page("How it works", "", gate=True, member=True)
        self.assertIn(">Home</a>", page)
        self.assertNotIn(">Dashboard</a>", page)


class Events(unittest.TestCase):
    def test_box_is_never_an_actor(self):
        self.assertIn("The owner", sbwebevents.event_text({"kind": "invite_created", "user": "box", "email": "b@x.io"}))
        txt = sbwebevents.event_text({"kind": "tools_updated", "user": "box"})
        self.assertNotIn(">box<", txt)


if __name__ == "__main__":
    unittest.main()
