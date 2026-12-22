"""Tests for the laptop side of lib/sbme.py: push to the machines and `box me import` skipping machine sessions.
    python3 -m unittest tests.test_me_laptop -v"""

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
try:
    import sbtestenv  # noqa: F401,E402
except ImportError:
    pass
import sbme  # noqa: E402

SESSION = ('{"type":"user","sessionId":"s1","cwd":"/w","timestamp":"2027-01-01T00:00:00Z",'
           '"message":{"role":"user","content":"hello from the laptop"}}\n'
           '{"type":"assistant","sessionId":"s1","timestamp":"2027-01-01T00:00:05Z",'
           '"message":{"role":"assistant","model":"m","content":[{"type":"text","text":"hi"}]}}\n')


def laptop_home(d):
    proj = os.path.join(d, ".claude", "projects", "-w")
    os.makedirs(proj)
    path = os.path.join(proj, "s1.jsonl")
    with open(path, "w") as f:
        f.write(SESSION)
    os.utime(path, (1_700_000_000, 1_700_000_000))  # not "still being written"
    return d


class Laptop(unittest.TestCase):
    def test_ingest_push_import(self):
        with tempfile.TemporaryDirectory() as lap, tempfile.TemporaryDirectory() as srv:
            laptop_home(lap)
            rep = sbme.ingest(lap, "ada-laptop")
            self.assertEqual(rep["parsed"], 1)
            sent = {}

            def fake_ssh(argv, input="", **kw):
                sent[argv[-4]] = input
                sbme.ensure_dir(srv)
                con = sbme.connect(sbme.db_path(srv))
                sbme.import_lines(con, input.splitlines(), sbme.hider(srv), skip_boxes={"birchbox"})
                con.close()
                return subprocess.CompletedProcess(argv, 0, "", "")

            out = sbme.push(lap, ["ada@100.64.0.2"], "ada-laptop", run=fake_ssh)
            self.assertEqual(out, {"ada@100.64.0.2": 1})
            sbme.push(lap, ["ada@100.64.0.2"], "ada-laptop", run=fake_ssh)  # the last minute again: harmless
            rows = sbme.search(srv, "laptop")
            self.assertEqual([r[1] for r in rows], ["ada-laptop"])  # stored once

    def test_push_failure_retries_next_time(self):
        with tempfile.TemporaryDirectory() as lap:
            laptop_home(lap)
            sbme.ingest(lap, "ada-laptop")
            bad = sbme.push(lap, ["h"], "ada-laptop",
                            run=lambda argv, **kw: subprocess.CompletedProcess(argv, 255, "", "no route"))
            self.assertTrue(str(bad["h"]).startswith("error"))
            again = sbme.push(lap, ["h"], "ada-laptop", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0))
            self.assertEqual(again, {"h": 1})

    def test_import_skips_machine_sessions(self):
        with tempfile.TemporaryDirectory() as lap, tempfile.TemporaryDirectory() as srv:
            laptop_home(lap)
            sbme.ingest(lap, "birchbox")  # pretends to be a treehouse machine
            lines = list(sbme.export_since(lap, 0, "birchbox"))
            sbme.ensure_dir(srv)
            con = sbme.connect(sbme.db_path(srv))
            self.assertEqual(sbme.import_lines(con, lines + ["not json", "[1]"], sbme.hider(srv), skip_boxes={"birchbox"}), 0)
            con.close()


if __name__ == "__main__":
    unittest.main()
