"""Every treehouse program loads the modules beside its own file, found by following links to the real file: one
version, never a mix of a checkout and the installed copy. Links matter for safety too: started through a link in a
folder someone else can write (/usr/local/bin/box is a link, and on NixOS so is /usr/lib/sharedbox), a program run by
root must not load a module put next to that link.
    python3 -m unittest tests.test_own_lib -v"""

import os
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)

LIB = os.path.realpath(sbtestenv.LIB)
LOAD = """import runpy, sys
try:
    runpy.run_path(sys.argv[1], run_name="loaded")
except SystemExit:  # sharedbox-route starts by itself: here it only prints its usage
    pass
import sbcommon
for name, m in sorted(sys.modules.items()):
    if name.startswith("sb") and getattr(m, "__file__", None):
        print(m.__file__)
"""


def programs():
    for name in sorted(os.listdir(LIB)):
        path = os.path.join(LIB, name)
        if "." not in name and os.path.isfile(path):
            with open(path) as f:
                if re.search(r"^sys\.path\.insert", f.read(), re.M):
                    yield name


class OwnFolder(unittest.TestCase):
    def test_modules_come_from_beside_the_real_file(self):
        names = list(programs())
        self.assertGreater(len(names), 10)
        with tempfile.TemporaryDirectory() as tmp:
            installed, theirs = os.path.join(tmp, "installed"), os.path.join(tmp, "theirs")
            os.symlink(LIB, installed)       # /usr/lib/sharedbox on NixOS
            os.mkdir(theirs)
            for f in os.listdir(LIB):
                if f.endswith(".py"):
                    with open(os.path.join(theirs, f), "w") as out:
                        out.write("raise RuntimeError('loaded a planted ' + __file__)\n")
            env = {k: v for k, v in os.environ.items() if k != "SHAREDBOX_LIB"}
            env["PYTHONPATH"] = theirs       # ignored: the programs start with python3 -I
            for name in names:
                with self.subTest(name):
                    with open(os.path.join(LIB, name)) as f:
                        self.assertEqual(f.readline().strip(), "#!/usr/bin/python3 -I")
                    link = os.path.join(theirs, name)
                    os.symlink(os.path.join(installed, name), link)
                    r = subprocess.run([sys.executable, "-I", "-c", LOAD, link], env=env, cwd=theirs,
                                       capture_output=True, text=True, timeout=60)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual({os.path.dirname(p) for p in r.stdout.split()}, {LIB})


if __name__ == "__main__":
    unittest.main()
