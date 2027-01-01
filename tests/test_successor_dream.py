"""Failures the two-member VM round trip does not inject."""
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
sys.path.insert(0, sbtestenv.LIB)
import sbsuccessordream as dream  # noqa: E402
import sbsuccessorgroup as group  # noqa: E402


class Dream(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.live = self.home / ".dream-coding"
        self.path = self.live / dream.DB
        self.path.parent.mkdir(parents=True)
        self.enterContext(mock.patch.multiple(dream, HOME=self.home, LIVE=self.live))

    def test_missing_project_keeps_warning_and_never_automatically_clones(self):
        folder = self.home / "repo"
        subprocess.run(["git", "init", "-q", folder], check=True)
        subprocess.run(["git", "-C", folder, "remote", "add", "origin", "https://example.org/git/repo"], check=True)
        (folder / "new").touch()
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE projection_projects(project_id,workspace_root,deleted_at);
                CREATE TABLE orchestration_v2_projection_threads(thread_id,project_id,deleted_at);
                INSERT INTO orchestration_v2_projection_threads VALUES('chat','p',NULL);
            """)
            db.execute("INSERT INTO projection_projects VALUES ('p', ?, NULL)", (str(folder),))
        inventory = dream.status()["projects"]
        self.assertTrue(inventory[0]["local_only"])
        dream.sb.write_json(self.live / "successor.json", {"capture": int(time.time()), "projects": inventory})
        folder.rename(self.home / "elsewhere")
        record = dream.status()
        self.assertEqual(record["projects"][0]["threads"], ["chat"])
        self.assertIn("box successor clone p", dream.describe(record))
        self.assertFalse(folder.exists())
        with mock.patch.object(dream.subprocess, "run") as run:
            dream.clone("p")
            self.assertEqual(run.call_args.args[0], ["git", "clone", "--", "https://example.org/git/repo", str(folder)])

    def test_wal_only_commit_invalidates_idle_copy(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE work(value)")
            before = dream.source_state(self.path)
            db.execute("INSERT INTO work VALUES ('later')")
            db.commit()
            after = dream.source_state(self.path)
            self.assertEqual(before[0], after[0])
            self.assertNotEqual(before, after)

    def test_damaged_reused_block_fails_end_to_end_digest(self):
        self.path.write_bytes(b"bad")
        stream = io.BytesIO(b"T3-2 oakbox 3 1\n=" + dream.hashlib.sha256(b"old").hexdigest().encode() + b"\n")
        with mock.patch.object(dream.copy, "_space"), self.assertRaisesRegex(ValueError, "checksum"):
            dream.receive(stream, "oakbox", self.path, self.home / "new")

    def test_changed_stage_cannot_displace_live_work(self):
        self.path.write_bytes(b"later")
        stage = self.home / "ready"
        path = stage / dream.DB
        path.parent.mkdir(parents=True)
        path.write_bytes(b"verified")
        dream.sb.write_json(stage / "successor.json", dict(source="oakbox", epoch=2,
                            capture=int(time.time()), identity=dream.identity(path)))
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Changed"):
            dream.install(self.home, "oakbox", 2)
        self.assertEqual(self.path.read_bytes(), b"later")

    def test_failed_account_does_not_block_another_or_replace_last_good_time(self):
        cfg = {"SUCCESSOR_MODE": "active", "BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"}
        view = {"ok": True, "members": [group.socket.gethostname().split(".")[0]], "main": "birchbox", "managed": True, "epoch": 2}
        now = int(time.time())
        with mock.patch.multiple(group, STATE=self.home, REPORT=self.home / "report",
                                 members=lambda: ["ada", "bob"], account=mock.Mock(side_effect=[0, now])), \
                mock.patch.object(group.site, "request", return_value=view), \
                mock.patch.object(group.sb, "load_config", return_value=cfg), \
                mock.patch.object(group.sbfed, "role", return_value="secondary"):
            group.refresh()
            self.assertEqual(group.ready(cfg, "birchbox", 2), {"bob": now})
            self.assertFalse(group.ready(cfg, "birchbox", 3))
