"""Nightly releases and stable-release draft notes (.github/release.py): versions, PR numbers, notes. No network."""

import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("sbrelease_t", os.path.join(ROOT, ".github", "release.py"))
rel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rel)


class Versions(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
