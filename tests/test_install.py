"""install.sh on the NixOS line: the code it copies for the package, and the settings it must leave alone."""
import os
import re
import subprocess
import tempfile
import unittest

import sbtestenv

INSTALL = os.path.join(sbtestenv.ROOT, "install.sh")


class CodeTo(unittest.TestCase):
    def test_every_program_and_module_is_copied(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["bash", INSTALL, "--code-to", d], check=True, capture_output=True)
            got = set(os.listdir(os.path.join(d, "lib", "sharedbox")))
            self.assertTrue(os.path.exists(os.path.join(d, "share", "sharedbox", "HELP.md")))
            shims = os.path.join(d, "lib", "sharedbox", "route-bin")   # links to one program (lib/sbroute.py)
            self.assertTrue(all(os.path.exists(os.path.join(shims, n)) for n in ("npm", "python3")))
            got.discard("route-bin")
        want = {f for sub in ("lib", "bin") for f in os.listdir(os.path.join(sbtestenv.ROOT, sub)) if f != "__pycache__"}
        self.assertEqual(got, want)


class Settings(unittest.TestCase):
    def test_the_owners_limits_are_never_rewritten(self):
        """A fresh machine once got the 2.x limits migration at its second start: MEMORY_HIGH, CPU_WEIGHT,
        PROJECT_TTL_DAYS and others went back to fixed numbers, whatever the owner had set by then."""
        with open(INSTALL) as f:
            text = f.read()
        self.assertNotIn("set_config", text)
        self.assertEqual(set(re.findall(r"\b(?:MEMORY|CPU|IO|PROJECT|CACHE)_[A-Z_]+=", text)), set())


if __name__ == "__main__":
    unittest.main()
