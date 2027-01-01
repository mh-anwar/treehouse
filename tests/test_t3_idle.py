"""T3 Code on one release channel, idle restarts onto the box's version, sleep, and the owner T3's move off T3's own
t3code.service (`box _t3-tick`, the janitor tick's t3 pass, the Machines card's version line).
Stdlib only: a synthetic T3 database, fake /proc/net/tcp, every systemctl call recorded instead of run.
    python3 -m unittest tests.test_t3_idle -v"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbwebmachines  # noqa: E402
TMP = tempfile.mkdtemp(prefix="sbt3idle-")
os.environ["HOME"] = TMP


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    argv, sys.argv = sys.argv, [name]
    try:
        loader.exec_module(mod)
    finally:
        sys.argv = argv
    return mod


box = sbtestenv.load_box()
janitor = load("janitor_t3idle", os.path.join(LIB, "sharedbox-janitor"))
sb = box.sb


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def make_db(path, now):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE orchestration_v2_projection_runs(run_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT);
        CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id TEXT, type TEXT, status TEXT, updated_at TEXT);
        CREATE TABLE orchestration_v2_projection_subagents(subagent_id TEXT, status TEXT, completed_at TEXT,
                                                           updated_at TEXT);
        CREATE TABLE scheduled_tasks(task_id TEXT, enabled INTEGER, next_run_at TEXT);
        CREATE TABLE auth_sessions(session_id TEXT, last_connected_at TEXT, revoked_at TEXT);
        CREATE TABLE effect_sql_migrations(migration_id INTEGER);
        INSERT INTO effect_sql_migrations VALUES (119);
    """)
    con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('a', 'completed', ?, ?)",
                (iso(now - 7200), iso(now - 3600)))
    con.execute("INSERT INTO auth_sessions VALUES ('s', ?, NULL)", (iso(now - 5400),))
    con.commit()
    return con


class Policy(unittest.TestCase):
    def test_stable_policy_refuses_nightly(self):
        doc = sb.t3_policy(dict(sb.load_config(), BRAND="", T3_CHANNEL=""))
        self.assertEqual(doc["schemaVersion"], 1)
        self.assertEqual(doc["organization"], "treehouse")
        self.assertEqual(doc["limits"], {"updates": {"mode": "auto", "allowNightly": False}})
        self.assertEqual(doc["supportUrl"], sbtestenv.SITE + "/_box/me")
        self.assertTrue(sb.t3_policy({"T3_CHANNEL": "nightly"})["limits"]["updates"]["allowNightly"])

    def test_write_keeps_someone_elses_policy(self):
        d = tempfile.mkdtemp(dir=TMP)
        path = os.path.join(d, "t3code", "policy.json")
        cfg = {"T3_CHANNEL": "stable"}
        self.assertIn("wrote", sb.write_t3_policy(cfg, path))
        self.assertEqual(sb.write_t3_policy(cfg, path), "")  # unchanged: nothing to do
        with open(path, "w") as f:
            json.dump({"schemaVersion": 1, "organization": "Example Corp"}, f)
        self.assertIn("left", sb.write_t3_policy(cfg, path))
        self.assertEqual(sb.read_json(path)["organization"], "Example Corp")


class Clients(unittest.TestCase):
    def test_counts_established_on_the_port(self):
        d = tempfile.mkdtemp(dir=TMP)
        hdr = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        with open(os.path.join(d, "tcp"), "w") as f:
            f.write(hdr + "   0: 1700A8C0:0EBE 0100007F:9C40 01 00000000:00000000 00:00000000 00000000  1000 0 1\n"
                          "   1: 1700A8C0:0EBE 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000 0 2\n"
                          "   2: 1700A8C0:1F90 0100007F:9C41 01 00000000:00000000 00:00000000 00000000  1000 0 3\n")
        with open(os.path.join(d, "tcp6"), "w") as f:
            f.write(hdr + "   0: 00000000000000000000000000000000:0EBE 00000000000000000000000001000000:9C42 01 0 0 0 0 0 4\n")
        self.assertEqual(sb.tcp_clients(0x0EBE, d), 2)   # 3774: one IPv4 + one IPv6 established, LISTEN not counted
        self.assertEqual(sb.tcp_clients(8080, d), 1)
        self.assertEqual(sb.tcp_clients(1234, os.path.join(d, "missing")), 0)


class DbWork(unittest.TestCase):
    def setUp(self):
        self.pressure = self.enterContext(mock.patch.object(sb, "read_psi", return_value={}))
        self.now = time.time()
        self.db = os.path.join(tempfile.mkdtemp(dir=TMP), "statev2.sqlite")
        self.con = make_db(self.db, self.now)
        self.addCleanup(self.con.close)

    def test_quiet_database(self):
        work, last_work, last_client = box.t3_db_work(self.db, self.now)
        self.assertEqual(work, [])
        self.assertAlmostEqual(last_work, self.now - 3600, delta=2)
        self.assertAlmostEqual(last_client, self.now - 5400, delta=2)

    def test_active_maintenance_does_not_read_history(self):
        self.con.executescript("""
            CREATE INDEX live_runs ON orchestration_v2_projection_runs(status,run_id)
              WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting');
            CREATE TABLE orchestration_v2_projection_provider_turns(status, started_at, completed_at);
            CREATE INDEX live_turns ON orchestration_v2_projection_provider_turns(started_at)
              WHERE status IN ('starting','running','waiting');
            CREATE INDEX live_tools ON orchestration_v2_projection_turn_items(turn_item_id)
              WHERE type IN ('command_execution', 'dynamic_tool', 'subagent')
              AND status IN ('pending', 'running', 'waiting');
        """)
        for table, values in (
            ("runs", "('r','queued',?,NULL)"),
            ("provider_turns", "('running',?,NULL)"),
            ("turn_items", "('i','dynamic_tool','running',?)"),
        ):
            with self.subTest(table=table):
                self.con.execute(f"INSERT INTO orchestration_v2_projection_{table} VALUES {values}",
                                 (iso(self.now - 60),))
                self.con.commit()
                observed = []
                reader = sqlite3.connect(self.db)
                reader.set_trace_callback(observed.append)
                with mock.patch.object(sqlite3, "connect", return_value=reader):
                    why, seen, _ = box.t3_db_work(self.db, self.now, first_busy=True)
                self.assertTrue(why)
                self.assertEqual(seen, self.now)
                self.assertFalse(any("max(" in sql or "rowid IN" in sql for sql in observed))
                self.assertTrue(all("USING" in self.con.execute("EXPLAIN QUERY PLAN " + sql).fetchone()[3]
                                    for sql in observed if sql.startswith("SELECT")))
                self.con.execute(f"DELETE FROM orchestration_v2_projection_{table} WHERE status IN ('running','queued')")

    def test_unfamiliar_tool_state_is_still_busy_without_a_live_index_hit(self):
        self.con.execute("CREATE INDEX tool_cover ON orchestration_v2_projection_turn_items(type,status)")
        self.con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES ('i','subagent','resuming',?)",
                         (iso(self.now - 60),))
        self.con.commit()
        self.assertIn("a command, tool or subagent is running",
                      box.t3_db_work(self.db, self.now, first_busy=True)[0])

    def test_quiet_fallback_keeps_timestamps(self):
        self.assertEqual(box.t3_db_work(self.db, self.now, first_busy=True),
                         box.t3_db_work(self.db, self.now))

    def test_disk_pressure_defers_maintenance_before_opening_history(self):
        self.pressure.return_value = {"full": 25}
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("opened history")):
            work, seen, _ = box.t3_db_work(self.db, self.now, first_busy=True)
        self.assertTrue(work)
        self.assertEqual(seen, self.now)
        self.assertFalse(box.t3_db_work(self.db, self.now)[0])  # explicit diagnostics
        self.pressure.return_value = {"full": 24}
        self.assertFalse(box.t3_db_work(self.db, self.now, first_busy=True)[0])

    def test_slow_fallback_defers_maintenance_and_releases_snapshot(self):
        self.assertEqual(self.con.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.con.execute("PRAGMA busy_timeout = 0")
        self.con.executemany("INSERT INTO orchestration_v2_projection_runs VALUES (?, 'completed', ?, ?)",
                             ((str(i), iso(self.now - 3600), iso(self.now - 1800)) for i in range(2048)))
        self.con.commit()
        observed = []
        interrupted = []

        class Reader(sqlite3.Connection):
            def execute(self, *args):
                try:
                    return super().execute(*args)
                except sqlite3.OperationalError as ex:
                    if ex.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                        interrupted.append(args[0])
                    raise

        reader = sqlite3.connect(self.db, factory=Reader)
        reader.set_trace_callback(observed.append)

        def clock():
            return 100.0 if any("FROM orchestration_v2_projection_runs WHERE status NOT IN" in s
                                for s in observed) else 1.0

        with mock.patch.object(sqlite3, "connect", return_value=reader), mock.patch.object(time, "monotonic", clock):
            work, seen, _ = box.t3_db_work(self.db, self.now, first_busy=True)
        self.assertTrue(interrupted)
        self.assertIn("idle check took too long", work)
        self.assertEqual(seen, self.now)
        self.assertEqual(self.con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
        self.assertFalse(box.t3_db_work(self.db, self.now)[0])

    def test_timestamp_failure_cannot_authorize_maintenance(self):
        for table in ("auth_sessions", "orchestration_v2_projection_runs"):
            with self.subTest(table=table):
                reader = sqlite3.connect(self.db)
                reader.set_authorizer(lambda op, name, col, *_:
                                      sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_READ and name == table
                                      and col in ("last_connected_at", "requested_at") else sqlite3.SQLITE_OK)
                with mock.patch.object(sqlite3, "connect", return_value=reader):
                    reasons, _, _ = box.t3_db_work(self.db, self.now, first_busy=True)
                self.assertTrue(any("can't verify the last" in reason for reason in reasons))

    def test_running_turn_subagent_and_due_task(self):
        self.con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('b', 'running', ?, NULL)",
                         (iso(self.now - 60),))
        self.con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES ('s', 'running', NULL, ?)",
                         (iso(self.now - 30),))
        self.con.execute("INSERT INTO scheduled_tasks VALUES ('t', 1, ?)", (iso(self.now + 600),))
        self.con.commit()
        work, last_work, _ = box.t3_db_work(self.db, self.now)
        self.assertIn("an agent turn is running", work)
        self.assertIn("a subagent is running", work)
        self.assertIn("a scheduled task is due", work)
        self.assertAlmostEqual(last_work, self.now - 60, delta=2)

    def test_finished_one_time_task_doesnt_keep_t3_awake(self):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("CREATE TABLE scheduled_tasks(task_id TEXT, enabled INTEGER, next_run_at TEXT, schedule_json TEXT)")
        self.assertFalse(box.t3_tasks_on(con))
        con.execute("""INSERT INTO scheduled_tasks VALUES ('done', 1, NULL, '{"type":"once","runAt":"x"}')""")
        con.execute("""INSERT INTO scheduled_tasks VALUES ('off', 0, ?, '{"type":"interval"}')""", (iso(self.now),))
        self.assertFalse(box.t3_tasks_on(con))  # ran already: T3 never fires it again
        con.execute("""INSERT INTO scheduled_tasks VALUES ('hook', 1, NULL, '{"type":"webhook"}')""")
        self.assertTrue(box.t3_tasks_on(con))  # arrives through T3's relay connection: needs T3 up
        con.execute("DELETE FROM scheduled_tasks WHERE task_id = 'hook'")
        con.execute("""INSERT INTO scheduled_tasks VALUES ('soon', 1, ?, '{"type":"once","runAt":"x"}')""",
                    (iso(self.now + 600),))
        self.assertTrue(box.t3_tasks_on(con))
        old = sqlite3.connect(":memory:")  # a layout without schedule_json: any enabled task counts
        self.addCleanup(old.close)
        old.execute("CREATE TABLE scheduled_tasks(task_id TEXT, enabled INTEGER, next_run_at TEXT)")
        old.execute("INSERT INTO scheduled_tasks VALUES ('t', 1, NULL)")
        self.assertTrue(box.t3_tasks_on(old))

    def test_crash_leftovers_dont_count(self):
        # a "running" row last touched two days ago is from a crash: it must not keep T3 awake forever
        self.con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('c', 'running', ?, NULL)",
                         (iso(self.now - 2 * 86400),))
        self.con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES ('i', 'subagent', 'running', ?)",
                         (iso(self.now - 2 * 86400),))
        self.con.commit()
        self.assertEqual(box.t3_db_work(self.db, self.now)[0], [])

    def test_older_t3_without_some_tables(self):
        # tables this version doesn't have (runtime requests, launch workflows here) count as nothing
        self.assertEqual(box.t3_db_work(self.db, self.now)[0], [])

    def test_unreadable_counts_as_working(self):
        bad = os.path.join(os.path.dirname(self.db), "bad.sqlite")
        with open(bad, "w") as f:
            f.write("not a database at all, but long enough to be read as one" * 20)
        work = box.t3_db_work(bad, self.now)[0]
        self.assertTrue(work and all("can't" in w for w in work))


class Tick(unittest.TestCase):
    """t3_tick's decisions with every outside call replaced."""

    def setUp(self):
        self.now = 1_800_000_000.0
        self.calls = []
        self.st = {"up": True, "socket": "active", "version": "0.1.12", "work": [], "proc": [],
                   "last_work": self.now - 4 * 3600, "last_client": self.now - 4 * 3600, "clients": 0,
                   "scheduled": False, "started": self.now - 70 * 3600, "owner": False, "ports": (20000, 20099)}
        st = self.st
        patches = {
            "t3_connect_state": lambda: None,
            "shutil": box.shutil, "t3_ports": lambda: st["ports"], "is_t3_owner": lambda: st["owner"],
            "t3_env": lambda: ("100.64.0.5", 20000, {"T3CODE_PORT": "20099"}),
            "t3_up": lambda h, e: st["up"], "t3_db_work": lambda now=None, first_busy=False: (list(st["work"]), st["last_work"],
                                                                           st["last_client"]),
            "t3_proc_work": lambda: list(st["proc"]), "t3_db_state": lambda: (False, st["scheduled"]),
            "t3_running_version": lambda: st["version"], "t3_write_units": lambda h, e: False,
            "t3_runtime_info": lambda: {"startedAt": iso(st["started"]), "serverVersion": st["version"]},
            "t3_prune_runtimes": lambda keep: [], "t3_ensure": lambda *a, **k: self.calls.append(("ensure",)),
            "sctl": self.sctl, "T3_TICK_STATE": os.path.join(tempfile.mkdtemp(dir=TMP), "t3-tick.json"),
        }
        for k, v in patches.items():
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        for k, v in {"tailscale_ip4": lambda: "100.64.0.5", "tcp_clients": lambda port: st["clients"]}.items():
            self.addCleanup(setattr, box.sb, k, getattr(box.sb, k))
            setattr(box.sb, k, v)
        which = box.shutil.which
        box.shutil.which = lambda n, *a, **k: "/usr/local/bin/t3" if n == "t3" else which(n, *a, **k)
        self.addCleanup(setattr, box.shutil, "which", which)

    def sctl(self, *args, capture=False):
        self.calls.append(args)
        if args[0] == "restart":
            self.st["version"] = "0.1.13"
        if args[:2] == ("start", box.T3_SOCKET):
            self.st["socket"] = "active"
        out = self.st["socket"] if args[:2] == ("is-active", box.T3_SOCKET) else ""
        if args[:2] == ("is-enabled", box.T3_SOCKET):
            out = self.st.get("enabled", "enabled")
        if args[:2] == ("is-active", box.T3_UNIT):
            out = "active" if self.st["up"] else "inactive"
        return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    def tick(self, **plan):
        p = {"target": "0.1.13", "idle_hours": 3, "quiet_min": 20, "hackathon": False}
        p.update(plan)
        return box.t3_tick(p, now=self.now)

    def acted(self, verb):
        return [c for c in self.calls if c and c[0] == verb]

    def test_restarts_onto_the_box_version_when_quiet(self):
        out = self.tick()
        self.assertEqual(out["action"], "restarted")
        self.assertEqual(out["version"], "0.1.13")
        self.assertEqual(self.acted("restart"), [("restart", box.T3_UNIT)])  # T3 only: the socket stays

    def test_never_restarts_mid_turn(self):
        self.st["work"] = ["an agent turn is running"]
        out = self.tick()
        self.assertEqual(out["action"], "")
        self.assertEqual(self.acted("restart"), [])
        self.st["work"], self.st["proc"] = [], ["commands an agent started are still running"]
        self.assertEqual(self.tick()["action"], "")
        self.assertEqual(self.tick(busy_cpu=True)["action"], "")
        self.assertEqual(self.acted("restart"), [])

    def test_active_process_skips_the_database(self):
        with mock.patch.object(box, "t3_db_work", side_effect=AssertionError("unneeded history read")):
            self.assertIn("an agent is using the CPU", self.tick(busy_cpu=True)["busy"])
            self.st["proc"] = ["commands an agent started are still running"]
            self.assertEqual(self.tick()["busy"], self.st["proc"])
        self.assertFalse(self.acted("restart"))

    def test_command_started_during_database_read_defers_restart(self):
        with mock.patch.object(box, "t3_proc_work", side_effect=[[], ["new command"]]):
            self.assertEqual(self.tick()["busy"], ["new command"])
        self.assertFalse(self.acted("restart"))

    def test_waits_for_the_quiet_stretch(self):
        self.st["last_work"] = self.now - 5 * 60  # a turn ended five minutes ago
        self.assertEqual(self.tick()["action"], "")
        self.now += 10 * 60
        self.assertEqual(self.tick()["action"], "")  # 15 minutes
        self.now += 10 * 60
        self.assertEqual(self.tick()["action"], "restarted")

    def test_same_version_is_left_alone_with_a_client(self):
        self.st["version"], self.st["clients"] = "0.1.13", 1
        out = self.tick()
        self.assertEqual((out["action"], out["clients"]), ("", 1))
        self.assertEqual(self.acted("stop"), [])

    def test_copied_identity_is_renewed_only_while_t3_is_stopped(self):
        home = tempfile.mkdtemp(dir=TMP)
        ud = os.path.join(home, "userdata")
        os.makedirs(ud)
        path, old = os.path.join(ud, "environment-id"), "00000000-1111-2222-3333-444444444444"
        with open(path, "w") as f:
            f.write(old + "\n")
        os.chmod(path, 0o664)
        self.addCleanup(os.environ.pop, "T3CODE_HOME", None)
        os.environ["T3CODE_HOME"] = home
        self.addCleanup(setattr, box, "T3_ID_RENEW", box.T3_ID_RENEW)
        box.T3_ID_RENEW = os.path.join(home, "t3-id-renew")
        self.assertFalse(box.t3_id_renew(old))  # T3 is running: it reads the file only when it starts
        self.assertEqual(box.t3_env_id(), old)
        self.st["version"] = "0.1.13"
        self.assertEqual(self.tick()["action"], "asleep")  # the tick renews it once T3 sleeps
        self.st["up"] = False
        self.tick()
        new = box.t3_env_id()
        self.assertTrue(new and new != old)
        with open(path) as f:
            self.assertEqual(f.read(), new + "\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o664)
        bak = [n for n in os.listdir(ud) if n.startswith("environment-id.bak-")]
        with open(os.path.join(ud, bak[0])) as f:
            self.assertEqual(f.read(), old + "\n")
        self.assertFalse(os.path.exists(box.T3_ID_RENEW))
        self.assertFalse(box.t3_id_renew(old))  # already renewed: nothing more

    def test_sleeps_after_idle_hours(self):
        self.st["version"] = "0.1.13"
        out = self.tick()
        self.assertEqual((out["action"], out["state"]), ("asleep", "asleep"))
        self.assertEqual(self.acted("stop"), [("stop", box.T3_PROXY, box.T3_UNIT)])  # never the socket
        self.assertEqual([c for c in self.calls if box.T3_SOCKET in c and c[0] != "is-active"], [])

    def test_no_sleep_in_hackathon_with_tasks_or_too_soon(self):
        self.st["version"] = "0.1.13"
        self.assertEqual(self.tick(hackathon=True)["action"], "")
        self.st["scheduled"] = True
        self.assertEqual(self.tick()["action"], "")
        self.st["scheduled"], self.st["last_client"] = False, self.now - 2 * 3600
        self.assertEqual(self.tick()["action"], "")
        self.assertEqual(self.tick(idle_hours=0)["action"], "")
        self.assertEqual(self.acted("stop"), [])

    def test_a_restart_counts_as_activity(self):
        # just woken (started a minute ago): the idle clock starts then, not at the last work in the database
        self.st["version"], self.st["started"] = "0.1.13", self.now - 60
        self.assertEqual(self.tick()["action"], "")

    def test_a_port_that_systemd_gave_up_on_opens_again_never_one_a_person_closed(self):
        self.st.update(up=False, socket="failed")
        out = self.tick()
        self.assertEqual((out["state"], out["action"]), ("asleep", "revived"))
        self.assertIn(("start", box.T3_SOCKET), self.calls)
        for st in ({"socket": "failed", "enabled": "disabled"}, {"socket": "inactive"}):   # `box t3 stop`
            self.calls.clear()
            self.st.update(st)
            self.assertEqual((self.tick()["state"], self.acted("start")), ("off", []), st)

    def test_asleep_wakes_only_for_scheduled_tasks(self):
        self.st["up"] = False
        self.assertEqual(self.tick()["state"], "asleep")
        self.assertEqual(self.acted("ensure"), [])
        self.st["scheduled"] = True
        self.assertEqual(self.tick()["action"], "woke")
        self.assertEqual(len(self.acted("ensure")), 1)

    def test_owner_moves_off_t3code_service_once_quiet(self):
        self.st.update(owner=True, ports=None)
        moved = []
        for k, v in {"t3_old_installed": lambda: True, "t3_old_active": lambda: True,
                     "t3_move_owner": lambda plan: moved.append(plan) or ""}.items():
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        out = self.tick()  # the tick hasn't watched a quiet stretch itself yet
        self.assertEqual((out["state"], out["action"]), ("legacy", ""))
        self.now += 25 * 60
        self.st["work"] = ["an agent turn is running"]
        self.assertEqual(self.tick()["action"], "")
        self.now += 10 * 60
        self.st["work"] = []
        self.assertEqual(self.tick()["action"], "")  # that turn was seen 10 minutes ago; quiet means 20
        self.now += 15 * 60
        out = self.tick()
        self.assertEqual(out["action"], "moved")
        self.assertEqual(len(moved), 1)

    def test_owner_move_failure_is_reported(self):
        self.st.update(owner=True, ports=None)
        for k, v in {"t3_old_installed": lambda: True, "t3_old_active": lambda: True,
                     "t3_move_owner": lambda plan: "sb-t3.service didn't start"}.items():
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        self.tick()
        self.now += 3600
        out = self.tick()
        self.assertEqual(out["action"], "move-failed")
        self.assertIn("didn't start", out["why"])
        self.now += 600  # each try restarts the owner T3: not again every tick
        out = self.tick()
        self.assertEqual(out["action"], "")
        self.assertIn("trying again later", out["why"])
        self.assertEqual(self.tick(target="0.1.14")["action"], "move-failed")  # a new version: try it now
        self.now += box.T3_MOVE_RETRY
        self.assertEqual(self.tick(target="0.1.14")["action"], "move-failed")

    def test_reply_passes_roots_check(self):
        out = self.tick()
        self.assertTrue(janitor.valid_t3_reply(json.loads(json.dumps(out))))
        self.assertFalse(janitor.valid_t3_reply(dict(out, action="rm -rf")))
        self.assertFalse(janitor.valid_t3_reply(dict(out, state="hacked")))


class UnitFiles(unittest.TestCase):
    def test_an_account_without_user_units_gets_its_folder(self):
        """The T3 tick writes the units itself (not only t3_ensure): an account that never had a user unit has no
        ~/.config/systemd/user yet, and the tick crashed on it every 10 minutes."""
        units = os.path.join(tempfile.mkdtemp(dir=TMP), "config", "systemd", "user")
        sctl = []
        with mock.patch.object(box, "UNIT_DIR", units), mock.patch.object(box, "t3_ports", lambda: (20000, 20099)), \
                mock.patch.object(box, "is_friend", lambda: True), \
                mock.patch.object(box, "sctl", lambda *a, **k: sctl.append(a)):
            self.assertTrue(box.t3_write_units("100.64.0.5", {"T3CODE_PORT": "20099"}))
        self.assertEqual(sorted(os.listdir(units)), sorted([box.T3_UNIT, box.T3_PROXY, box.T3_SOCKET]))
        self.assertIn(("daemon-reload",), sctl)


class JanitorPass(unittest.TestCase):
    """The tick's t3 pass: which accounts, what root passes in, what it records."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.pws = {}
        for name, uid, units in (("alice", 2001, ["sb-t3.socket"]), ("bob", 2002, []),
                                 ("owner", 1000, ["t3code.service"])):
            d = os.path.join(self.home, name, ".config", "systemd", "user")
            os.makedirs(d)
            for u in units:
                open(os.path.join(d, u), "w").close()
            self.pws[name] = type("PW", (), {"pw_name": name, "pw_uid": uid, "pw_dir": os.path.join(self.home, name)})()
        self.plans = []
        self.events = []
        patches = [(janitor.pwd, "getpwnam", lambda n: self.pws[n]),
                   (janitor.sb, "owner_account", lambda cfg: self.pws["owner"]),
                   (janitor.sb, "busy_agents", lambda uids, seconds=0: {99: (2001, "claude")}),
                   (janitor.sb, "t3_box_version", lambda: "0.1.13"),
                   (janitor.sb, "log_event", lambda kind, user=None, **kw: self.events.append((kind, user, kw))),
                   (janitor.sb, "T3_STATE", os.path.join(self.home, "t3.json")),
                   (janitor.pwd, "getpwall", lambda: list(self.pws.values())),
                   (janitor, "user_pass", self.user_pass)]
        for obj, k, v in patches:
            self.addCleanup(setattr, obj, k, getattr(obj, k))
            setattr(obj, k, v)

    def user_pass(self, pw, plan, cmd, check):
        self.assertEqual(cmd, "_t3-tick")
        self.plans.append((pw.pw_name, plan))
        rep = {"state": "running", "version": "0.1.12" if pw.pw_name == "alice" else "0.1.14-nightly.1",
               "target": plan["target"], "action": "restarted" if pw.pw_name == "alice" else "", "why": "from 0.1.12",
               "clients": 0, "busy": [], "idle_min": 30, "owner": pw.pw_name == "owner"}
        if pw.pw_name == "owner":
            rep["state"] = "legacy"
        self.assertTrue(check(rep))
        return rep

    def test_accounts_plans_state_and_events(self):
        cfg = {"HACKATHON": "1", "T3_IDLE_STOP_HOURS": "3", "T3_RESTART_QUIET_MIN": "20", "T3_CHANNEL": ""}
        janitor.t3_pass(cfg, {"alice": {}, "bob": {}})
        self.assertEqual([n for n, _ in self.plans], ["alice", "owner"])  # bob has no T3 socket
        plans = dict(self.plans)
        self.assertTrue(plans["alice"]["busy_cpu"])
        self.assertFalse(plans["owner"]["busy_cpu"])
        self.assertEqual((plans["alice"]["target"], plans["alice"]["hackathon"], plans["alice"]["idle_hours"]),
                         ("0.1.13", True, 3.0))
        with open(janitor.sb.T3_STATE) as f:
            st = json.load(f)
        self.assertEqual(st["target"], "0.1.13")
        self.assertEqual(st["accounts"]["owner"]["state"], "legacy")
        self.assertEqual(st["accounts"]["alice"]["last"]["action"], "restarted")
        self.assertEqual([(k, u) for k, u, _ in self.events], [("t3_restarted", "alice")])


    def test_former_owner_gets_its_tick_to_give_the_port_up(self):
        old = type("PW", (), {"pw_name": "olda", "pw_uid": 1001, "pw_dir": os.path.join(self.home, "olda")})()
        os.makedirs(os.path.join(old.pw_dir, ".sharedbox"))
        open(os.path.join(old.pw_dir, ".sharedbox", "t3-managed"), "w").close()
        self.pws["olda"] = old
        self.assertEqual([p.pw_name for p in janitor.former_owners({}, self.pws["owner"], {"alice": {}})], ["olda"])
        janitor.t3_pass({}, {"alice": {}, "bob": {}})
        self.assertIn("olda", [n for n, _ in self.plans])
        open(os.path.join(old.pw_dir, ".sharedbox", "t3-retired"), "w").close()  # done: no more ticks for it
        self.assertEqual(janitor.former_owners({}, self.pws["owner"], {}), [])
        self.assertEqual(janitor.former_owners({}, old, {}), [])  # the owner itself never is one
        os.unlink(os.path.join(old.pw_dir, ".sharedbox", "t3-retired"))
        # the configured owner account doesn't exist here (settings from another machine): nobody gives anything up
        self.assertEqual(janitor.former_owners({}, None, {}), [])
        self.assertTrue(janitor.valid_t3_reply({"state": "off", "version": "", "action": "retired", "why": "x",
                                                "clients": 0, "idle_min": 0, "busy": []}))


class OwnerChange(unittest.TestCase):
    """The owner account changed on this machine: the old owner account's sb-t3 gives the owner T3 port up (data kept),
    and comes back if the account is the owner again."""

    sctl, tick = Tick.sctl, Tick.tick

    def setUp(self):
        Tick.setUp(self)
        d = tempfile.mkdtemp(dir=TMP)
        for k, v in {"T3_MANAGED_MARK": os.path.join(d, "t3-managed"), "T3_RETIRED_MARK": os.path.join(d, "t3-retired"),
                     "is_friend": lambda: False, "t3_ports": lambda: box.owner_t3_ports() if self.st["owner"] else None}.items():
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        # the configured owner: this account while st["owner"], else another real account; None: no such account
        self.owner_pw = type("PW", (), {"pw_name": "newowner", "pw_uid": box.ME.pw_uid + 1})()
        p = mock.patch.object(box.sb, "owner_account",
                              lambda cfg: box.ME if self.st["owner"] else self.owner_pw)
        p.start()
        self.addCleanup(p.stop)
        open(box.T3_MANAGED_MARK, "w").close()

    def test_old_owner_gives_the_port_up_once(self):
        out = self.tick()
        self.assertEqual((out["action"], out["state"]), ("retired", "off"))
        self.assertIn(("disable", "--now", box.T3_SOCKET), self.calls)
        self.assertIn(("stop", box.T3_PROXY, box.T3_UNIT), self.calls)
        self.assertTrue(os.path.exists(box.T3_RETIRED_MARK) and os.path.exists(box.T3_MANAGED_MARK))
        self.calls.clear()
        out = self.tick()
        self.assertEqual((out["action"], self.calls), ("", []))  # nothing more to do; no T3 work for it

    def test_owner_again_gets_its_t3_back(self):
        self.tick()
        self.st["owner"] = True
        self.calls.clear()
        self.tick()
        self.assertIn(("enable", "--now", box.T3_SOCKET), self.calls)
        self.assertFalse(os.path.exists(box.T3_RETIRED_MARK))

    def test_never_retired_while_the_configured_owner_account_is_missing_here(self):
        self.owner_pw = None   # e.g. settings copied from a machine whose owner has another account name
        out = self.tick()
        self.assertNotEqual(out["action"], "retired")
        self.assertNotIn(("disable", "--now", box.T3_SOCKET), self.calls)
        self.assertFalse(os.path.exists(box.T3_RETIRED_MARK))

    def test_a_friend_or_the_owner_is_never_retired(self):
        self.st["owner"] = True
        with mock.patch.object(box.subprocess, "run", side_effect=AssertionError("unexpected external CLI")):
            reply = self.tick()
        self.assertNotEqual(reply["action"], "retired")
        self.assertIsNone(reply["connect"])
        self.assertFalse(os.path.exists(box.T3_RETIRED_MARK))


class OwnerPorts(unittest.TestCase):
    def test_defaults_and_config(self):
        cfg = dict(box.CFG)
        self.addCleanup(lambda: (box.CFG.clear(), box.CFG.update(cfg)))
        box.CFG.update(OWNER_T3_PORT="", OWNER_T3_INNER_PORT="")
        self.assertEqual(box.owner_t3_ports(), (3773, 3774))
        box.CFG.update(OWNER_T3_PORT="3773", OWNER_T3_INNER_PORT="3790")
        self.assertEqual(box.owner_t3_ports(), (3773, 3790))


class Versions(unittest.TestCase):
    def test_machines_line(self):
        d = sbwebmachines.clean_summary({"v": 1, "t3_target": "0.1.13", "t3_accounts": {
            "alice": {"v": "0.1.13", "s": "asleep"}, "bob": {"v": "0.1.12", "s": "running"},
            "ada": {"v": "0.1.14-nightly.20261128.5372", "s": "legacy"}, "../x": {"v": "1.0.0", "s": "running"},
            "eve": {"v": "<script>", "s": "pwned"}}})
        self.assertNotIn("../x", d["t3_accounts"])
        self.assertEqual(d["t3_accounts"]["eve"], {"v": "", "s": ""})
        line = sbwebmachines.t3_versions_line(d, {"bob": "Bob"})
        self.assertIn("0.1.13", line)
        self.assertIn("Bob still has <code>0.1.12</code>", line)
        self.assertIn("T3's own service", line)
        same = sbwebmachines.t3_versions_line({"t3_target": "0.1.13", "t3_accounts": {"a": {"v": "0.1.13", "s": "running"}}}, {})
        self.assertEqual(same, "")  # nothing to say when every account has the machine's version



class NewOwnerT3(unittest.TestCase):
    """A new machine's owner never had T3's own t3code.service: their T3 runs under `box t3` from the start."""
    def test_marked_once_only_when_there_is_nothing_to_move(self):
        d = tempfile.mkdtemp(dir=TMP)
        st = {"owner": True, "old": False, "t3": "/usr/local/bin/t3", "busy": True}
        for k, v in {"T3_MANAGED_MARK": os.path.join(d, "t3-managed"), "T3_RETIRED_MARK": os.path.join(d, "t3-retired"),
                     "is_t3_owner": lambda: st["owner"], "t3_old_installed": lambda: st["old"],
                     "t3_runtime_info": lambda: {}}.items():
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        with mock.patch.object(box.shutil, "which", lambda n: st["t3"]), \
                mock.patch.object(box.sb, "tcp_listening", lambda p: st["busy"] and p == 3773):
            self.assertFalse(box.owner_t3_fresh())          # the owner runs T3 some other way on its port: kept
            self.assertFalse(os.path.exists(box.T3_MANAGED_MARK))
            st["busy"] = False
            st["old"] = True
            self.assertFalse(box.owner_t3_fresh())          # T3's own service is there: the tick moves it later
            st["old"], st["owner"] = False, False
            self.assertFalse(box.owner_t3_fresh())          # a friend's account: its T3 has its block already
            st["owner"], st["t3"] = True, None
            self.assertFalse(box.owner_t3_fresh())          # no T3 installed
            st["t3"] = "/usr/local/bin/t3"
            self.assertTrue(box.owner_t3_fresh())
            self.assertTrue(os.path.exists(box.T3_MANAGED_MARK))
            self.assertFalse(box.owner_t3_fresh())          # once

if __name__ == "__main__":
    unittest.main()
