"""The explicit Successor check reads only the saved owner T3, including a moved public site."""
import contextlib
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbadminsuccessor as admin  # noqa: E402
import sbbackupauto as auto  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbt3snapshot as snapshot  # noqa: E402


class Snapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.owner = pwd.getpwuid(os.geteuid())
        self.enterContext(mock.patch.object(sb, "owner_account", return_value=self.owner))
        self.enterContext(mock.patch.object(auto, "T3_COPIES", str(self.tmp)))
        self.db = self.tmp / self.owner.pw_name / "statev2.sqlite"
        self.db.parent.mkdir()
        self.now = time.time()

    def make(self, path):
        db = self.enterContext(contextlib.closing(sqlite3.connect(path, isolation_level=None)))
        db.executescript("""
            CREATE TABLE projection_projects(project_id, deleted_at);
            CREATE TABLE orchestration_v2_projection_threads(thread_id, project_id, deleted_at);
            CREATE TABLE orchestration_v2_projection_messages(thread_id, role, payload_json);
            INSERT INTO projection_projects VALUES ('p', NULL);
            INSERT INTO orchestration_v2_projection_threads VALUES ('t', 'p', NULL);
            INSERT INTO orchestration_v2_projection_messages VALUES ('t', 'user', 'private message');
        """)
        return db

    def state(self):
        return snapshot.inspect_copy(str(self.db), self.now, 7200)["state"]

    def test_sqlite_online_backup_is_checked_without_touching_it(self):
        src = self.tmp / "source"
        live = self.make(src)
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t', 'assistant', 'answer')")
        with mock.patch.object(auto, "free_total", return_value=(80 << 30, 100 << 30)):
            self.assertEqual(auto.copy_db(str(src), str(self.db)), 0)
        before = self.db.stat()
        result = snapshot.owner_copy({})
        self.assertEqual(result["state"], "ok")
        self.assertNotIn("private", str(result))
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])
        self.assertEqual(self.db.stat().st_ctime_ns, before.st_ctime_ns)

    def test_missing_corrupt_empty_and_unrelated_files(self):
        self.assertEqual(self.state(), "missing")
        self.assertFalse(self.db.exists())
        self.db.touch()
        self.assertEqual(self.state(), "empty")
        self.db.write_bytes(b"not SQLite")
        self.assertEqual(self.state(), "unreadable")
        self.db.unlink()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE unrelated(x)")
        self.assertEqual(self.state(), "unreadable")
        other = self.tmp / "other"
        self.db.rename(other)
        self.db.symlink_to(other)
        self.assertEqual(self.state(), "unreadable")

    def test_deleted_threads_and_orphaned_messages_do_not_count(self):
        db = self.make(self.db)
        db.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=1")
        self.assertEqual(self.state(), "empty")
        db.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=NULL, thread_id='other'")
        self.assertEqual(self.state(), "empty")
        db.execute("DELETE FROM orchestration_v2_projection_messages")
        self.assertEqual(self.state(), "empty")

    def test_expiry_tracks_backup_interval_and_sidecars_are_rejected(self):
        self.make(self.db)
        os.utime(self.db, (self.now, self.now - 8500))
        self.assertEqual(snapshot.owner_copy({})["state"], "stale")
        self.assertEqual(snapshot.owner_copy({"BACKUP_EVERY_HOURS": "2"})["state"], "ok")
        os.utime(self.db, (self.now, self.now + 500))
        self.assertEqual(self.state(), "future")
        os.utime(self.db, (self.now, self.now))
        Path(str(self.db) + "-wal").touch()
        self.assertEqual(self.state(), "incomplete")

    def test_moved_site_requires_its_own_snapshot(self):
        self.make(self.db)
        cfg = {"OWNER_T3_PORT": "4000", "OWNER_SITE_T3": f"4100 {self.tmp}"}
        self.assertEqual(snapshot.owner_copy(cfg)["state"], "missing")
        moved = self.tmp / (self.owner.pw_name + "@site") / self.db.name
        moved.parent.mkdir()
        self.make(moved)
        self.assertEqual(snapshot.owner_copy(cfg)["state"], "ok")

    def test_timeout_and_failure_are_not_readiness(self):
        with mock.patch.object(snapshot.subprocess, "run", side_effect=subprocess.TimeoutExpired("check", 40)):
            self.assertEqual(snapshot.owner_copy({})["state"], "timeout")
        st = {"me": "birchbox", "mode": "active", "order": ["oakbox"], "role_locked": False,
              "witness": "https://example.net", "ineligible": {}, "copies": "on"}
        with mock.patch.object(admin, "successor_status", return_value=st), mock.patch.object(admin.glob, "glob", return_value=[]):
            cfg = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"}
            result = admin.successor_test(cfg)
            self.assertFalse(result["ready"])
            self.assertEqual(result["status"]["t3_snapshot"]["state"], "missing")
            self.make(self.db)
            result = admin.successor_test(cfg)
            self.assertEqual(result["status"]["t3_snapshot"]["state"], "ok")
            self.assertFalse(result["ready"])
            self.assertIn("standby machine", str(result["issues"]))
