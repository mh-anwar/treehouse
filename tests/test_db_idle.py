"""sbdbidle: idle database stacks stop only after a full quiet period with no outside client and no agent working on
their project; never under a keep-running entry. Stdlib only, no root, no Docker.
    python3 -m unittest discover -s tests -v"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbdbidle as d  # noqa: E402

H = 3600


def member(name="pg", started=0.0, labels=None, ips=("172.19.0.6",)):
    return {"id": name + "-id", "name": name, "image": "postgres:17", "pid": 0, "started": started,
            "network": "bridge", "ips": list(ips), "labels": labels or {}}


class Decide(unittest.TestCase):
    def test_full_quiet_period_after_first_sighting(self):
        now = 1_000_000.0
        rec, stop = d.decide({}, "s", [member()], 0, 0.0, now, 2)
        self.assertFalse(stop)                       # never on first sight, however old the container
        self.assertEqual(rec["used"], now)
        _, stop = d.decide(rec, "s", [member()], 0, 0.0, now + 1.9 * H, 2)
        self.assertFalse(stop)
        _, stop = d.decide(rec, "s", [member()], 0, 0.0, now + 2 * H, 2)
        self.assertTrue(stop)

    def test_clients_agents_restarts_and_keep_reset_or_block(self):
        now, prev = 1_000_000.0, {"used": 1_000_000.0 - 5 * H}
        self.assertFalse(d.decide(prev, "s", [member()], 1, 0.0, now, 2)[1])      # a client is connected
        self.assertFalse(d.decide(prev, "s", [member()], None, 0.0, now, 2)[1])   # can't tell: in use
        self.assertFalse(d.decide(prev, "s", [member()], 0, now - H, now, 2)[1])  # agent worked on it 1 h ago
        self.assertFalse(d.decide(prev, "s", [member(started=now - H)], 0, 0.0, now, 2)[1])  # restarted 1 h ago
        self.assertFalse(d.decide(prev, "s", [member()], 0, 0.0, now, 2, keep={"s"})[1])
        self.assertFalse(d.decide(prev, "s", [member("pg")], 0, 0.0, now, 2, keep={"pg"})[1])
        self.assertFalse(d.decide(prev, "s", [member()], 0, 0.0, now, 0)[1])      # DB_IDLE_STOP_HOURS=0
        self.assertTrue(d.decide(prev, "s", [member()], 0, now - 3 * H, now, 2)[1])


class Keys(unittest.TestCase):
    def test_project_folder_and_name_tie_transcripts_to_a_stack(self):
        keys = d.stack_keys("uoft-index", [member("supabase_db_uoft-index",
                                                  labels={"com.supabase.cli.workdir": "/home/a/services/uoft_db"})])
        self.assertIn("-home-a-services-uoft-db", keys)
        self.assertIn("uoft-db", keys)
        self.assertIn("uoft-index", keys)
        keys = d.stack_keys("legacy-siege-mongo", [member("legacy-siege-mongo")])
        self.assertIn("legacy-siege", keys)
        self.assertNotIn("db", d.stack_keys("db", [member("db")]))  # too short to match anything safely

    def test_last_agent_write_only_counts_matching_projects(self):
        home = tempfile.mkdtemp()
        base = os.path.join(home, ".claude", "projects")
        for name, age in (("-home-a-legacy-siege-x", 3 * H), ("-home-a-other", 60)):
            os.makedirs(os.path.join(base, name))
            f = os.path.join(base, name, "s.jsonl")
            open(f, "w").close()
            t = time.time() - age
            os.utime(f, (t, t))
        now = time.time()
        got = d.last_agent_write(home, {"legacy-siege"}, now - 2 * H)
        self.assertAlmostEqual(got, now - 3 * H, delta=5)        # the busy "other" project doesn't count
        self.assertEqual(d.last_agent_write(home, {"nothing-here"}, now - 2 * H), 0.0)


class Clients(unittest.TestCase):
    TCP = ("  sl  local_address rem_address   st\n"
           "   0: 00000000:6989 00000000:0000 0A\n"      # listening 27017
           "   1: 020011AC:6989 010011AC:C6DC 01\n"      # 172.17.0.2:27017 <- 172.17.0.1 (outside): counts
           "   2: 0100007F:6989 0100007F:9C40 01\n"      # loopback (mongot <-> mongod): doesn't
           "   3: 020011AC:6989 030011AC:1F90 01\n"      # from 172.17.0.3, a member of the stack: doesn't
           "   4: 020011AC:9C41 08080808:01BB 01\n")     # outgoing to the internet: not a client

    def test_only_outside_clients_count(self):
        m = [dict(member("mongo", ips=("172.17.0.2",)), pid=4242),
             dict(member("app", ips=("172.17.0.3",)), pid=4243)]
        real_open = open

        def fake_open(path, *a, **k):
            if path in ("/proc/4242/net/tcp", "/proc/4243/net/tcp"):
                import io
                return io.StringIO(self.TCP if "4242" in path else "  sl\n")
            if path.endswith("/net/tcp6"):
                raise OSError
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", fake_open), mock.patch.object(d, "_netns", lambda pid: f"net:[{pid}]"):
            self.assertEqual(d.outside_clients(m), 1)
        host = [dict(member("h"), pid=4242, network="host")]
        self.assertIsNone(d.outside_clients(host))                # shares the machine's network: can't tell


if __name__ == "__main__":
    unittest.main()
