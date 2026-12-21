"""Nightly releases and stable-release draft notes (.github/release.py): versions, PR numbers, notes. No network."""

import importlib.util
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("sbrelease_t", os.path.join(ROOT, ".github", "release.py"))
rel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rel)


class Versions(unittest.TestCase):
    """The Debian/Ubuntu line's plain vX.Y.Z tags (release/2.4)."""
    def setUp(self):
        rel.use_line("")

    def tearDown(self):
        rel.use_line("nixos-" if rel.release_line() == "nixos" else "")

    def test_newest(self):
        tags = ["v2.1.0", "v2.2.0", "v2.3.0-nightly.20261214.3", "v2.10.0-rc1", "install-counter", "v2.3.0"]
        self.assertEqual(rel.newest(tags), "v2.3.0")
        self.assertEqual(rel.newest(tags[:3]), "v2.3.0-nightly.20261214.3")
        self.assertEqual(rel.newest(tags[:3], stable_only=True), "v2.2.0")
        self.assertEqual(rel.newest(["v1.9.0", "v1.10.0"]), "v1.10.0")
        self.assertEqual(rel.newest(["v1.1.0-nightly.20260102.1", "v1.1.0-nightly.20260101.9"]),
                         "v1.1.0-nightly.20260102.1")

    def test_nightly_tag_is_next_minor(self):
        self.assertEqual(rel.nightly_tag("v2.2.0", "20261214", "7"), "v2.3.0-nightly.20261214.7")
        self.assertEqual(rel.nightly_tag("v2.2.1", "20261214", "7"), "v2.3.0-nightly.20261214.7")
        self.assertTrue(rel.NIGHTLY_RE.match(rel.nightly_tag("", "20261214", "1")))


class Notes(unittest.TestCase):
    def test_pr_numbers(self):
        subjects = ["tools: x (#82)", "Merge pull request #71 from someone/branch", "direct push", "again (#82)"]
        self.assertEqual(rel.pr_numbers(subjects), [82, 71])

    def test_release_note_section_wins(self):
        body = "Why.\n\n## Release note\nBackups every hour.\nOff until you pick a drive.\n\n## Tests\nran"
        out = rel.render([{"number": 74, "title": "backup: restic (#74)", "body": body},
                          {"number": 75, "title": "net: fix (#75)", "body": "no section"},
                          {"number": None, "title": "direct push", "body": ""}])
        self.assertEqual(out.splitlines(), ["- Backups every hour. (#74)", "  Off until you pick a drive.",
                                            "- net: fix (#75)", "- direct push"])




class NixOSLine(unittest.TestCase):
    """main's NixOS line: nixos-vX.Y.Z tags, which updaters of the 2.4 line never match."""
    def setUp(self):
        rel.use_line("nixos-")

    def tearDown(self):
        rel.use_line("nixos-" if rel.release_line() == "nixos" else "")

    def test_main_is_the_nixos_line(self):
        self.assertEqual(rel.release_line(), "nixos")

    def test_plain_tags_are_another_line(self):
        tags = ["v2.4.1", "v2.4.0", "nixos-v3.0.0-nightly.20261222.5"]
        self.assertEqual(rel.newest(tags), "nixos-v3.0.0-nightly.20261222.5")
        self.assertEqual(rel.newest(tags, stable_only=True), "")

    def test_first_nightly_is_the_next_major(self):
        self.assertEqual(rel.nightly_tag("", "20261222", "7", "v2.4.1"), "nixos-v3.0.0-nightly.20261222.7")
        self.assertEqual(rel.nightly_tag("nixos-v3.0.0", "20261230", "9", "v2.4.1"), "nixos-v3.1.0-nightly.20261230.9")

    def test_old_updaters_never_see_them(self):
        old_stable = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")              # 2.4's sharedbox-update RELEASE_RE
        old_nightly = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$")
        for t in ("nixos-v3.0.0", "nixos-v3.1.0-nightly.20261230.9"):
            self.assertIsNone(old_stable.match(t))
            self.assertIsNone(old_nightly.match(t))

if __name__ == "__main__":
    unittest.main()
