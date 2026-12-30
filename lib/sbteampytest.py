"""A pytest plugin with a result for machines: how many tests passed and how many failed. JUnit XML can't say it, a test that was expected
to fail and passed looks like any other there. The merge queue loads it into the project's own pytest (lib/sbteamchecks.py), and only by
name, so a pytest that a test starts itself doesn't write over the result."""

import json
import os


class Results:
    passed = failed = 0

    def pytest_runtest_logreport(self, report):
        self.failed += report.outcome == "failed"
        self.passed += report.when == "call" and report.outcome == "passed" and not hasattr(report, "wasxfail")

    def pytest_collectreport(self, report):
        self.failed += report.failed

    def pytest_unconfigure(self):
        with open(os.environ["TREEHOUSE_RESULTS"], "w") as f:
            json.dump({"passed": self.passed, "failed": self.failed}, f)


def pytest_configure(config):
    if not hasattr(config, "workerinput"):       # several processes: the first one hears of every test
        config.pluginmanager.register(Results())
