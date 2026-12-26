"""sbdbidle: idle database stacks stop only after a full quiet period with no outside client and no agent working on
their project; never under a keep-running entry. Stdlib only, no root, no Docker.
    python3 -m unittest discover -s tests -v"""

import io
import contextlib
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
        keys = d.stack_keys("notes-index", [member("supabase_db_notes-index",
                                                  labels={"com.supabase.cli.workdir": "/home/a/services/notes_db"})])
        self.assertIn("-home-a-services-notes-db", keys)
        self.assertIn("notes-db", keys)
        self.assertIn("notes-index", keys)
        keys = d.stack_keys("shop-api-mongo", [member("shop-api-mongo")])
        self.assertIn("shop-api", keys)
        self.assertNotIn("db", d.stack_keys("db", [member("db")]))  # too short to match anything safely

    def test_last_agent_write_only_counts_matching_projects(self):
        home = tempfile.mkdtemp()
        base = os.path.join(home, ".claude", "projects")
        for name, age in (("-home-a-shop-api-x", 3 * H), ("-home-a-other", 60)):
            os.makedirs(os.path.join(base, name))
            f = os.path.join(base, name, "s.jsonl")
            open(f, "w").close()
            t = time.time() - age
            os.utime(f, (t, t))
        now = time.time()
        got = d.last_agent_write(home, {"shop-api"}, now - 2 * H)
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


class Scope(unittest.TestCase):
    """Root only stops what a treehouse account started, and never trusts paths the account controls."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        import pwd
        me = pwd.getpwuid(os.getuid())
        self.home = os.path.join(self.d, "home", "amy")
        os.makedirs(os.path.join(self.home, ".config", "treehouse"))
        self.pw = pwd.struct_passwd(("amy", "x", me.pw_uid, me.pw_gid, "", self.home, "/bin/bash"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def test_system_docker_only_stops_stacks_from_an_account_home(self):
        accts = {"amy": self.pw}
        mine = [member(labels={"com.docker.compose.project.working_dir": os.path.join(self.home, "app")})]
        homeserver = [member(labels={"com.docker.compose.project.working_dir": "/opt/immich"})]
        plain = [member()]
        self.assertEqual(d.stack_owner(mine, accts), self.pw)
        self.assertIsNone(d.stack_owner(homeserver, accts))
        self.assertIsNone(d.stack_owner(plain, accts))
        trick = [member(labels={"com.docker.compose.project.working_dir": self.home + "x/app"})]
        self.assertIsNone(d.stack_owner(trick, accts))           # /home/amyx is not under /home/amy

        found = {"app": mine, "immich": homeserver, "pg": plain}
        stopped = []
        old = time.time() - 10 * H
        with mock.patch.object(d, "docker_bin", lambda: "/usr/bin/docker"), \
                mock.patch.object(d, "accounts", lambda cfg, users: accts), \
                mock.patch.object(d, "own_socket", lambda p, uid: False), \
                mock.patch.object(d.os.path, "exists", lambda p: p == "/var/run/docker.sock"), \
                mock.patch.object(d, "system_docker_running", lambda: True), \
                mock.patch.object(d, "stacks", lambda exe, sock: found), \
                mock.patch.object(d, "outside_clients", lambda m: 0), \
                mock.patch.object(d, "last_agent_write", lambda *a: 0.0), \
                mock.patch.object(d, "busy_here", lambda *a: False), \
                mock.patch.object(d.sb, "read_json", lambda *a: {f"system/{k}": {"used": old} for k in found}), \
                mock.patch.object(d, "_docker", lambda exe, sock, args, timeout=60: stopped.append(args) or (0, "", "")), \
                mock.patch.object(d.sb, "write_json", lambda *a, **k: None), \
                mock.patch.object(d.sb, "log_event", lambda *a, **k: None):
            acts = d.run({"DB_IDLE_STOP_HOURS": "2"}, [])
        self.assertEqual([a[1] for a in acts], ["app"])
        self.assertEqual(len(stopped), 1)

    def test_docker_that_cannot_be_asked_is_not_no_databases(self):
        """On NixOS the path led to treehouse's own `docker`, which failed, and every machine read that as "no databases"."""
        with contextlib.redirect_stderr(io.StringIO()) as err, mock.patch.object(d, "_docker", lambda *a, **k: (126, "", "cannot execute")):
            self.assertIsNone(d.stacks("docker", "/x.sock"))
        self.assertIn("cannot execute", err.getvalue())
        with mock.patch.object(d, "_docker", lambda *a, **k: (0, "", "")):
            self.assertEqual(d.stacks("docker", "/x.sock"), {})
        with tempfile.TemporaryDirectory() as t:
            ours, real, link = (os.path.join(t, n) for n in ("sharedbox-docker", "docker-29", "docker"))
            for p in (ours, real):
                with open(p, "w") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(p, 0o755)
            os.symlink(ours, link)
            self.assertIsNone(d.sb.real_docker((link, os.path.join(t, "none"))))
            self.assertEqual(d.sb.real_docker((link, real)), real)

    def test_unobserved_time_cannot_count_as_idle(self):
        now = 1_000_000.0
        for replies in ([(1, "", "offline")], [(0, "pg", ""), (1, "", "timeout")],
                        [(0, "pg", ""), (0, "[]", "")], [(0, "pg", ""), (0, "{", "")]):
            with self.subTest(replies=replies), contextlib.redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(d, "docker_bin", return_value="docker"), \
                    mock.patch.object(d, "accounts", return_value={"amy": self.pw}), \
                    mock.patch.object(d, "own_socket", return_value=True), \
                    mock.patch.object(d, "system_docker_running", return_value=False), \
                    mock.patch.object(d, "_docker", side_effect=replies), \
                    mock.patch.object(d.sb, "read_json", return_value={"amy/pg": {"used": now - 3 * H}}), \
                    mock.patch.object(d.sb, "write_json") as save:
                self.assertEqual(d.run({"DB_IDLE_STOP_HOURS": "2"}, [], now=now), [])
                saved = save.call_args.args[1].get("amy/pg", {})
                self.assertFalse(d.decide(saved, "pg", [member()], 0, 0, now + 600, 2)[1])
                self.assertIn("docker", err.getvalue())

    def test_socket_must_be_the_accounts_own(self):
        import socket as so
        sock = os.path.join(self.d, "docker.sock")
        s = so.socket(so.AF_UNIX)
        s.bind(sock)
        self.addCleanup(s.close)
        self.assertTrue(d.own_socket(sock, os.getuid()))
        self.assertFalse(d.own_socket(sock, os.getuid() + 1))    # someone else's
        link = os.path.join(self.d, "link.sock")
        os.symlink(sock, link)
        self.assertFalse(d.own_socket(link, os.getuid()))        # a symlink to another daemon's socket
        self.assertFalse(d.own_socket(os.path.join(self.d, "none"), os.getuid()))

    def test_keep_file_is_read_safely(self):
        keep = os.path.join(self.home, d.KEEP_FILE)
        with open(keep, "w") as f:
            f.write("# mine\npg\n\nmongo\n")
        self.assertEqual(d.keep_list(self.home, os.getuid()), {"pg", "mongo"})
        self.assertEqual(d.keep_list(self.home, os.getuid() + 1), set())   # not the account's own file
        os.unlink(keep)
        os.mkfifo(keep)                                                   # would hang a plain open()
        self.assertEqual(d.keep_list(self.home, os.getuid()), set())
        os.unlink(keep)
        other = os.path.join(self.d, "other")
        with open(other, "w") as f:
            f.write("pg\n")
        os.symlink(other, keep)
        self.assertEqual(d.keep_list(self.home, os.getuid()), set())
        os.unlink(keep)
        self.assertEqual(d.keep_list(self.home, os.getuid()), set())


if __name__ == "__main__":
    unittest.main()
