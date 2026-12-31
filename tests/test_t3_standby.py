"""Exercise the actual SQLite backup, transfer protocol and recovery on temporary homes only."""
import contextlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbbackupauto as backup  # noqa: E402
import sbt3standby as standby  # noqa: E402


class Priority(unittest.TestCase):
    def test_priority_is_optional_and_never_promotes_idle_work(self):
        with mock.patch.object(standby.subprocess, "run") as run:
            run.return_value.stdout = b"idle"
            standby._background_io()
            self.assertEqual(run.call_count, 1)
            run.return_value.stdout = b"none: prio 0"
            standby._background_io()
            self.assertEqual(run.call_args.args[0], ["ionice", "-c", "2", "-n", "7", "-p", str(os.getpid())])
            run.side_effect = FileNotFoundError()
            standby._background_io()

    def test_no_delay_on_healthy_drives_and_bounded_delay_on_stalls(self):
        step = standby._yield_on_stalls()
        with mock.patch.object(standby.sb, "read_psi") as read, mock.patch.object(time, "sleep") as pause:
            read.return_value = {"full": 24.9}
            step()
            pause.assert_not_called()
            read.return_value = {"full": 25}
            for _ in range(1600):
                step()
            read.assert_called_with("io", include_recent=True)
            self.assertEqual(pause.call_count, 1500)
            pause.assert_called_with(0.04)

    def test_priority_targets_transfers_and_drills_only(self):
        with mock.patch.object(standby, "_background_io") as lower, mock.patch.object(standby, "run"):
            for op in ("check", "recover", "recover-previous", "recover-older"):
                standby.command({}, op, "oak")
            lower.assert_not_called()
            for op in ("export", "fetch", "rehearse"):
                standby.command({}, op, "oak")
            self.assertEqual(lower.call_count, 3)


class Standby(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(standby, "_background_io"))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.home / "standby"
        self.folder.mkdir()
        self.path = self.folder / "statev2.sqlite"
        self.owner = SimpleNamespace(pw_name="example", pw_dir=str(self.home), pw_uid=os.geteuid())
        self.space = self.enterContext(mock.patch.object(backup, "free_total", return_value=(80 << 30, 100 << 30)))
        self.live = self.home / backup.T3_DB
        self.live.parent.mkdir(parents=True)
        db = self.enterContext(contextlib.closing(sqlite3.connect(self.live, isolation_level=None)))
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE projection_projects(project_id, deleted_at);
            CREATE TABLE orchestration_v2_projection_threads(thread_id, project_id, deleted_at);
            CREATE TABLE orchestration_v2_projection_messages(thread_id, role);
            INSERT INTO projection_projects VALUES ('p', NULL);
            INSERT INTO orchestration_v2_projection_threads VALUES ('t', 'p', NULL);
            INSERT INTO orchestration_v2_projection_messages VALUES ('t', 'user');
        """)
        out = io.BytesIO()
        standby.export({}, self.owner, "oak", out)
        self.wire = out.getvalue()

    def test_writer_can_commit_during_yield_without_changing_the_snapshot(self):
        dst = self.folder / "copy"
        with contextlib.closing(sqlite3.connect(self.live, isolation_level=None, timeout=0)) as writer:
            writer.executescript("CREATE TABLE body(data); INSERT INTO body VALUES (zeroblob(5000000));")
            def write():
                writer.execute("INSERT INTO body VALUES ('another commit')")
            self.assertEqual(backup.copy_db(str(self.live), str(dst), yield_io=write), 0)
            self.assertGreater(writer.execute("SELECT count(*) FROM body").fetchone()[0], 1)
        with contextlib.closing(sqlite3.connect(dst)) as saved:
            self.assertEqual(saved.execute("SELECT length(data) FROM body").fetchall(), [(5000000,)])
            self.assertEqual(saved.execute("PRAGMA quick_check").fetchone(), ("ok",))

    def receive(self, wire, code=0):
        with mock.patch.object(standby.subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.stdout = io.BytesIO(wire)
            proc.wait.return_value = code
            result = standby.fetch(self.folder, "oak", "oak", 7200)
            self.assertIn("StrictHostKeyChecking=yes", popen.call_args.args[0])
            return result

    def test_recover_twice_keeps_both_and_live_history_separate(self):
        self.assertEqual(self.receive(self.wire)["state"], "ok")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mtime_ns, int(self.wire.split(b"\n", 1)[0].split()[3]))
        first = Path(standby.recover(self.folder, "oak", 7200)["home"]) / backup.T3_DB
        first.write_bytes(b"local change")
        second = Path(standby.recover(self.folder, "oak", 7200)["home"]) / backup.T3_DB
        self.assertEqual(first.read_bytes(), b"local change")
        self.assertEqual(second.read_bytes(), self.path.read_bytes())
        self.assertFalse(second.samefile(self.live))
        self.assertFalse(second.samefile(self.path))

    def test_disposable_restore_exercises_the_writer_and_cleans_up_after_failure(self):
        self.receive(self.wire)
        before = self.path.read_bytes()
        self.assertTrue(standby.recover(self.folder, "oak", 7200, rehearse=True)["rehearsed"])
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        with mock.patch.object(standby.shutil, "copy2", side_effect=OSError("out of space")):
            with self.assertRaises(OSError):
                standby.recover(self.folder, "oak", 7200, rehearse=True)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), before)

    def test_interrupted_corrupt_wrong_source_or_failed_ssh_preserves_last_success(self):
        self.receive(self.wire)
        before = self.path.stat().st_ino
        for wire, code in [(self.wire[:-1], 0), (self.wire + b"x", 0), (self.wire, 1),
                           (self.wire.replace(b" oak ", b" elm "), 0),
                           (self.wire[:-1] + bytes([self.wire[-1] ^ 1]), 0)]:
            with self.assertRaises(standby.Refused):
                self.receive(wire, code)
            self.assertEqual(self.path.stat().st_ino, before)
            self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.space.return_value = (100, 100 << 30)
        with self.assertRaisesRegex(standby.Refused, "free space"):
            self.receive(self.wire)
        self.assertEqual(self.path.stat().st_ino, before)

    def test_equal_count_replacement_and_lost_messages_preserve_both_generations(self):
        self.receive(self.wire)
        with contextlib.closing(sqlite3.connect(self.live, isolation_level=None)) as db:
            def update(sql):
                db.executescript(sql)
                out = io.BytesIO()
                standby.export({}, self.owner, "oak", out)
                self.receive(out.getvalue())
            update("INSERT INTO orchestration_v2_projection_messages VALUES ('t', 'assistant')")
            with self.assertRaisesRegex(standby.Refused, "missing"):
                update("DELETE FROM orchestration_v2_projection_messages WHERE role='assistant'")
            with self.assertRaisesRegex(standby.Refused, "missing"):
                update("UPDATE orchestration_v2_projection_threads SET thread_id='x';"
                       "UPDATE orchestration_v2_projection_messages SET thread_id='x'")
        with mock.patch.object(standby.time, "time", return_value=time.time() + 9000):
            old = standby.recover(self.folder, "oak", float("inf"), previous=True)
            self.assertEqual((Path(old["home"]) / backup.T3_DB).read_bytes(), self.wire.split(b"\n", 1)[1])
            self.assertGreater(old["age_s"], 7200)
        self.assertNotEqual(self.path.read_bytes(), (self.folder / "previous.sqlite").read_bytes())

    def test_partial_reset_does_not_replace_a_larger_history(self):
        with contextlib.closing(sqlite3.connect(self.live, isolation_level=None)) as db:
            db.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('second', 'p', NULL)")
            out = io.BytesIO()
            standby.export({}, self.owner, "oak", out)
            self.receive(out.getvalue())
            db.execute("DELETE FROM orchestration_v2_projection_threads WHERE thread_id='second'")
            out = io.BytesIO()
            standby.export({}, self.owner, "oak", out)
            with self.assertRaisesRegex(standby.Refused, "fewer conversations"):
                self.receive(out.getvalue())
            self.assertEqual(standby._thread_count(self.path), 2)

    def test_stale_older_and_relabelled_histories_refused(self):
        self.receive(self.wire)
        stamp = str(self.path.stat().st_mtime_ns).encode()
        with self.assertRaisesRegex(standby.Refused, "newer"):
            self.receive(self.wire.replace(stamp, str(int(stamp) - 1000).encode(), 1))
        with self.assertRaisesRegex(standby.Refused, "matches"):
            standby.recover(self.folder, "elm", 7200)
        with mock.patch.object(standby.time, "time", return_value=time.time() + 9000):
            with self.assertRaisesRegex(standby.Refused, "intervals"):
                standby.recover(self.folder, "oak", 7200)
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_automatic_export_rechecks_the_source_role(self):
        cfg = {"BOXES": "oak=100.64.0.1 elm=100.64.0.2", "BOX_ROLE": "secondary"}
        owner = SimpleNamespace(pw_uid=1200)
        with mock.patch.object(standby.sb, "owner_account", return_value=owner), \
                mock.patch.object(os, "geteuid", return_value=owner.pw_uid), \
                mock.patch.dict(os.environ, SSH_CONNECTION="100.64.0.2 1234 100.64.0.1 22",
                                SHAREDBOX_PRIMARY_SNAPSHOT="1"), mock.patch.object(standby.sys, "stdout") as out:
            out.isatty.return_value = False
            result = standby.command(cfg, "export", "oak")
            self.assertIn("main role", result["error"])
            out.buffer.write.assert_not_called()

    def test_only_site_owner_and_linked_machines(self):
        cfg = {"BOXES": "oak=100.64.0.1 elm=100.64.0.2"}
        with mock.patch.object(standby.sb, "owner_account", return_value=None):
            self.assertFalse(standby.command(cfg, "fetch", "oak")["ok"])
        with mock.patch.object(standby.sb, "owner_account", return_value=self.owner), \
                mock.patch.dict(os.environ, SSH_CONNECTION="100.64.0.3 1234 100.64.0.1 22"):
            self.assertFalse(standby.command(cfg, "fetch", "../oak")["ok"])
            self.assertFalse(standby.command(cfg, "export", "oak")["ok"])

    @unittest.skipIf(os.geteuid() == 0, "standby CLI requires an unprivileged account")
    def test_scheduled_transfer_holds_the_lock_through_the_writable_drill(self):
        import sbboxcore
        import sbmulti
        cfg = {"BOXES": "oak=100.64.0.1 elm=100.64.0.2"}
        folder = self.home / ".treehouse-standby" / "oak"
        folder.parent.mkdir(mode=0o700)
        folder.mkdir(mode=0o700)
        (folder / "previous.sqlite").write_bytes(b"old unrelated broken copy")
        restore = standby.recover

        def during_restore(*args, **kw):
            self.assertTrue(standby.command(cfg, "rehearse", "oak")["busy"])
            return restore(*args, **kw)

        with mock.patch.object(standby.sb, "owner_account", return_value=self.owner), \
                mock.patch.object(sbboxcore, "machine_name", return_value="elm"), \
                mock.patch.object(sbmulti, "ssh_dest", return_value="oak"), \
                mock.patch.dict(os.environ, SHAREDBOX_REHEARSE_AFTER_FETCH="1"), \
                mock.patch.object(standby.subprocess, "Popen") as popen, \
                mock.patch.object(standby, "recover", side_effect=during_restore) as drill:
            proc = popen.return_value.__enter__.return_value
            proc.stdout = io.BytesIO(self.wire)
            proc.wait.return_value = 0
            self.assertTrue(standby.command(cfg, "fetch", "oak")["rehearsed"])
            self.assertFalse(list(folder.glob("drill-*")))
            proc.stdout = io.BytesIO(self.wire[:-10])
            self.assertFalse(standby.command(cfg, "fetch", "oak")["ok"])
            drill.assert_called_once()
            self.assertEqual((folder / "statev2.sqlite").read_bytes(), self.wire.split(b"\n", 1)[1])
