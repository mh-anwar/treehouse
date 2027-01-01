"""Which VM tests a change gets on GitHub (.github/vm_tests.py), and that a nightly is made of the commit that was tested."""
import glob
import importlib.util
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
from test_release import ROOT, rel  # noqa: E402

_spec = importlib.util.spec_from_file_location("sbvmtests", os.path.join(ROOT, ".github", "vm_tests.py"))
vm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vm)


class Picked(unittest.TestCase):
    def test_what_a_change_needs(self):
        everything = [*vm.EVAL, *vm.TESTS]
        for paths, want in (
                (["README.md", "docs/nixos.md", "tests/test_web_tabs.py", "lib/sbwebpages.py"], []),
                (["lib/sbbackupauto.py"], ["vm-backup", "vm-drives"]),
                (["lib/sbt3standby.py", "lib/sbuptime.py"], ["vm-joining", "vm-standby"]),
                (["lib/sbnixremote.py", "docs/nixos.md"], ["vm-builders"]),
                (["lib/sbfed.py"], ["vm-builders", "vm-backup", "vm-emergency", "vm-full-disk", "vm-drives", "vm-installer-join", "vm-joining"]),
                (["nix/tests/default.nix"], vm.EVAL),
                (["nix/parts/something-new.nix"], everything), (["flake.lock"], everything)):
            self.assertEqual(vm.needed(paths), want, paths)

    def test_the_rules_name_real_files_and_tests(self):
        """A renamed file must not silently stop running its test."""
        for test, patterns in vm.TESTS.items():
            for p in patterns:
                self.assertTrue(glob.glob(os.path.join(ROOT, p)), f"{test}: {p}")
        nix = "".join(open(f).read() for f in glob.glob(os.path.join(ROOT, "nix", "tests", "*.nix")))
        for test in [*vm.EVAL, *vm.TESTS]:
            self.assertRegex(nix, rf"(?m)^\s*{test} =|^\s*{test.removeprefix('vm-')} =", test)


class Nightly(unittest.TestCase):
    def test_only_a_new_checked_commit_is_tested(self):
        head, passed, last = "a" * 40, "yes", "b" * 40
        def sh(*args, **kw):
            return head if "origin/main^{commit}" in args else last
        with mock.patch.object(rel, "sh", sh), mock.patch.object(rel, "tags", return_value=["nixos-v3.0.0"]), \
                mock.patch.object(rel, "checks_passed", lambda s: passed), mock.patch.object(rel, "output") as out, mock.patch("builtins.print"):
            self.assertEqual(rel.nightly_plan(), 0)
            out.assert_called_once_with(sha=head)
            out.reset_mock()
            for passed, last, code in (("no", last, 1), ("pending", last, 0), ("yes", head, 0)):
                self.assertEqual(rel.nightly_plan(), code)
            out.assert_not_called()

    def test_the_release_is_the_tested_commit(self):
        with mock.patch.object(rel, "sh") as sh, mock.patch("builtins.print"):
            self.assertEqual(rel.nightly("main", False), 2)
            sh.assert_not_called()
        with open(os.path.join(ROOT, ".github", "workflows", "nightly.yml")) as f:
            text = f.read()
        self.assertRegex(text, r"needs: \[ plan, test, image \]")
        self.assertEqual(len(re.findall(r"contents: write", text)), 1)      # only the job that publishes


if __name__ == "__main__":
    unittest.main()
