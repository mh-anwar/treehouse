"""Python's unittest, with a result for machines: `python3 sbteamunit.py FILE ARGS...` is `python3 -m unittest ARGS...` and writes to FILE
how many tests passed and how many didn't. The merge queue starts it (lib/sbteamchecks.py) with the project's own Python, so it needs
nothing but that, and old versions will do."""

import json
import os
import sys
import unittest


class Result(unittest.TextTestResult):
    passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        self.passed += err is None


class Runner(unittest.TextTestRunner):
    resultclass = Result

    def run(self, test):
        r = super().run(test)
        with open(FILE, "w") as f:
            json.dump({"passed": r.passed, "failed": len(r.failures) + len(r.errors) + len(r.unexpectedSuccesses)}, f)
        return r


if __name__ == "__main__":
    FILE = sys.argv.pop(1)
    if sys.path and os.path.realpath(sys.path[0]) == os.path.dirname(os.path.realpath(__file__)):
        sys.path[0] = os.getcwd()       # where `-m unittest` looks for the project's modules
    sys.argv[0] = "python3 -m unittest"
    unittest.main(module=None, testRunner=Runner)
