"""install.sh on the NixOS line: the settings it must leave alone."""
import os
import re
import unittest

import sbtestenv

INSTALL = os.path.join(sbtestenv.ROOT, "install.sh")


class Settings(unittest.TestCase):
    def test_the_owners_limits_are_never_rewritten(self):
        """A fresh machine once got the 2.x limits migration at its second start: CPU_WEIGHT, PROJECT_TTL_DAYS and
        others went back to fixed numbers, whatever the owner had set by then."""
        with open(INSTALL) as f:
            text = f.read()
        self.assertNotIn("set_config", text)
        self.assertEqual(set(re.findall(r"\b(?:MEMORY|CPU|IO|PROJECT|CACHE)_[A-Z_]+=", text)), set())


if __name__ == "__main__":
    unittest.main()
