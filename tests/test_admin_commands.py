"""Every admin command a text tells someone to run is one they can type: linked into /usr/local/sbin on NixOS
(nix/parts/core.nix) and by install.sh, or a tool of the NixOS package (nix/tools)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# `sudo NAME`, `NAME word`: a command to type. A bare `NAME` only names the part.
NAMED = re.compile(r"(?:\bsudo (?:-n )?|`)((?:sharedbox|treehouse)-[a-z-]+[a-z])(?= [a-z])|\bsudo (?:-n )?((?:sharedbox|treehouse)-[a-z-]+[a-z])")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", errors="replace") as f:
        return f.read()


def texts():
    for top in ("lib", "share", "docs", "nix/tools"):
        for d, _, files in os.walk(os.path.join(ROOT, top)):
            if "__pycache__" not in d:
                yield from (os.path.relpath(os.path.join(d, f), ROOT) for f in files)
    yield from ("INSTALL.md", "README.md", "install.sh")


class AdminCommands(unittest.TestCase):
    def test_every_command_a_text_names_can_be_typed(self):
        nixos = set(re.search(r"for c in (sharedbox-admin [^;]+);", read("nix", "parts", "core.nix")).group(1).split())
        script = set(re.findall(r"/usr/local/sbin/(sharedbox-[a-z-]+)", read("install.sh")))
        self.assertEqual(nixos, script)
        self.assertLessEqual(nixos, set(os.listdir(os.path.join(ROOT, "lib"))))
        there = nixos | set(os.listdir(os.path.join(ROOT, "nix", "tools")))
        named = {(a or b, p) for p in texts() for a, b in NAMED.findall(read(p))}
        self.assertGreater(len(named), 10)
        self.assertEqual(sorted((c, p) for c, p in named if c not in there), [])


if __name__ == "__main__":
    unittest.main()
