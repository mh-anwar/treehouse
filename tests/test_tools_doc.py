"""docs/tools.md lists the command line tools treehouse installs: a package added to or taken from nix/ without the
list changing would make it wrong for everybody who reads it."""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def rd(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


def installed():
    dev, core = rd("nix", "parts", "devbox.nix"), rd("nix", "parts", "core.nix")
    names = set()
    for which in ("minimal", "full"):
        body = re.search(rf"^  {which} = \[\n(.*?)^  \];", dev, re.M | re.S)[1]
        names |= set(re.findall(r'"([^"]+)"', re.sub(r"#.*", "", body)))
    return names | set(re.search(r"systemPackages = \[ pkg \] \+\+ \(with pkgs; \[(.*?)\]\)", core, re.S)[1].split())


class ToolsDoc(unittest.TestCase):
    def test_lists_exactly_what_is_installed(self):
        rows = [ln.strip("|").split("|") for ln in rd("docs", "tools.md").splitlines() if ln.startswith("| `")]
        listed = {p for r in rows if len(r) == 4 for p in re.findall(r"`([^`]+)`", r[3])}
        self.assertGreater(len(listed), 100)
        self.assertEqual(listed, installed())


if __name__ == "__main__":
    unittest.main()
