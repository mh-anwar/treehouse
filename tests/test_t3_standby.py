"""Exercise the actual SQLite backup, transfer protocol and recovery on temporary homes only."""
import contextlib
import hashlib
import io
import os
from pathlib import Path
import select
import signal
import socket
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
        promoted = standby.recover(self.folder, "oak", 7200, probe=True)
        second = Path(promoted["home"]) / backup.T3_DB
        self.assertEqual(promoted["capture"], int(self.path.stat().st_mtime))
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
        # An older main sends a header digest. A newer one must finish the
        # trailer before the standby can publish, even with a complete body.
        self.receive(self.wire)
        out = io.BytesIO()
        with mock.patch.dict(os.environ, SHAREDBOX_T3_STREAM_CHECKSUM="1"):
            standby.export({}, self.owner, "oak", out)
        streamed = out.getvalue()
        self.assertTrue(streamed.startswith(b"T3-2 oak "))
        self.assertEqual(self.receive(streamed)["state"], "ok")
        before = self.path.stat().st_ino
        damaged = bytearray(streamed)
        damaged[streamed.index(b"\n") + 1] ^= 1
        retained = set(self.folder.iterdir())
        for wire, code in [(self.wire[:-1], 0), (self.wire + b"x", 0), (streamed, 1),
                           (self.wire.replace(b" oak ", b" elm "), 0),
                           (self.wire[:-1] + bytes([self.wire[-1] ^ 1]), 0),
                           (streamed[:-65], 0), (streamed[:-1], 0), (streamed + b"x", 0),
                           (damaged, 0)]:
            with self.assertRaises(standby.Refused):
                self.receive(wire, code)
            self.assertEqual(self.path.stat().st_ino, before)
            self.assertEqual(set(self.folder.iterdir()), retained)
        for wire in (b"", streamed):
            with self.assertRaises(standby.TransferTimeout):
                self.receive(wire, standby.TRANSFER_TIMEOUT)
            self.assertEqual(set(self.folder.iterdir()), retained)
        self.space.return_value = (100, 100 << 30)
        with self.assertRaisesRegex(standby.Refused, "free space"):
            self.receive(self.wire)
        self.assertEqual(self.path.stat().st_ino, before)

    def test_killed_receiver_reclaims_only_its_incomplete_transfer_on_retry(self):
        self.receive(self.wire)
        saved = self.path.read_bytes()
        recovered = Path(standby.recover(self.folder, "oak", 7200)["home"])
        unrelated = self.folder / ".incoming-unrelated"
        unrelated.mkdir(mode=0o700)
        (unrelated / "CACHEDIR.TAG").write_bytes(backup.CACHE_TAG + b"\n")
        (unrelated / self.path.name).write_bytes(b"unrelated")
        unexpected = self.folder / "drill-unknown"
        unexpected.mkdir(mode=0o700)
        standby._scratch(unexpected)
        (unexpected / "notes").touch()
        (unexpected / ".t3").symlink_to(recovered / ".t3")
        known = set(self.folder.iterdir())
        pid = os.fork()
        if pid == 0:
            # A regular exception runs TemporaryDirectory cleanup, unlike
            # an owner worker killed during transfer or local verification.
            try:
                with mock.patch.object(standby, "_checked", side_effect=lambda *_a, **_k: os._exit(42)):
                    self.receive(self.wire)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 42)
        leftovers = set(self.folder.iterdir()) - known
        self.assertEqual(len(leftovers), 1)
        self.assertEqual(self.path.read_bytes(), saved)
        self.receive(self.wire)
        self.assertEqual(set(self.folder.iterdir()), known | {self.folder / "previous.sqlite"})
        self.assertEqual((unrelated / self.path.name).read_bytes(), b"unrelated")
        self.assertEqual((recovered / backup.T3_DB).read_bytes(), saved)

    def test_peer_lost_during_staging_releases_space_and_the_next_export(self):
        # The other interruption cases start after SQLite has already been copied.
        sender, peer = socket.socketpair()
        with sender, peer, sender.makefile("wb") as out:
            def staging(src, dst):
                Path(dst + ".tmp").write_bytes(b"partial")
                peer.shutdown(socket.SHUT_RDWR)
                # Stand in for a blocked SQLite call. The parent must
                # interrupt it before the worker finishes on its own.
                time.sleep(5)
                (self.home / "completed").touch()
                return 1
            with mock.patch.object(backup, "copy_db", staging):
                with self.assertRaisesRegex(standby.Refused, "closed"):
                    standby.export({}, self.owner, "oak", out)
        self.assertFalse((self.home / "completed").exists())
        self.assertFalse(list(self.home.glob(".t3-send-*")))
        standby.export({}, self.owner, "oak", io.BytesIO())

    def test_snapshot_survives_low_space_and_a_concurrent_commit(self):
        if not standby._page_reader(self.live):
            self.skipTest("requires SQLite shell with sqlite_dbpage")
        # A staged copy needs the full database plus a reserve. The live
        # sender has less than the reserve and must still include WAL rows.
        db = self.enterContext(contextlib.closing(sqlite3.connect(self.live, isolation_level=None)))
        db.executescript("CREATE TABLE payload(data); INSERT INTO payload VALUES (zeroblob(2097152));")

        class Chat(io.BytesIO):
            def write(self, data):
                if not self.tell():
                    db.execute("INSERT INTO payload VALUES ('after the capture')")
                return super().write(data)

        out = Chat()
        with mock.patch.dict(os.environ, SHAREDBOX_T3_STREAM_CHECKSUM="1", SHAREDBOX_T3_VERIFY_ON_RECEIPT="1"):
            with mock.patch.object(backup, "free_total", return_value=(3 << 30, 100 << 30)):
                standby.export({}, self.owner, "oak", out)
        self.receive(out.getvalue())
        with contextlib.closing(sqlite3.connect(self.path.as_uri() + "?immutable=1", uri=True)) as saved:
            self.assertEqual(saved.execute("SELECT length(data) FROM payload").fetchall(), [(2097152,)])
        self.assertEqual(db.execute("SELECT count(*) FROM payload").fetchone(), (2,))

    def large_history(self):
        if not standby._page_reader(self.live):
            self.skipTest("requires SQLite shell with sqlite_dbpage")
        db = self.enterContext(contextlib.closing(sqlite3.connect(self.live, isolation_level=None)))
        db.executescript("CREATE TABLE large(v); INSERT INTO large VALUES (zeroblob(1048576));")
        return db

    def test_stalled_standby_releases_the_live_wal_when_space_runs_low(self):
        # A healthy but unread socket never generates a disconnect event.
        db = self.large_history()
        sender, peer = socket.socketpair()
        with sender, peer, sender.makefile("wb") as out, mock.patch.dict(
                os.environ, SHAREDBOX_T3_STREAM_CHECKSUM="1", SHAREDBOX_T3_VERIFY_ON_RECEIPT="1"):
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
            with mock.patch.object(backup, "free_total", side_effect=[(2 << 30, 0), (100, 0)]), \
                    mock.patch.object(standby, "TRANSFER_SECONDS", 5):
                with self.assertRaisesRegex(standby.Refused, "live conversations"):
                    standby.export({}, self.owner, "oak", out)
        db.execute("PRAGMA busy_timeout=0")
        self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))

    def test_killed_export_supervisor_releases_a_blocked_transfer(self):
        # A connected standby can stop reading. If the supervisor itself
        # dies, neither the blocked sender nor SQLite may outlive it.
        db = self.large_history()
        sender, peer = socket.socketpair()
        with sender, peer:
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
            peer.settimeout(5)
            pid = os.fork()
            if not pid:
                try:
                    peer.close()
                    os.environ.update(SHAREDBOX_T3_STREAM_CHECKSUM="1", SHAREDBOX_T3_VERIFY_ON_RECEIPT="1")
                    with sender.makefile("wb") as out:
                        standby.export({}, self.owner, "oak", out)
                finally:
                    os._exit(1)
            sender.close()
            try:
                self.assertTrue(peer.recv(1, socket.MSG_PEEK))
            finally:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            poll = select.poll()
            poll.register(peer, select.POLLRDHUP)
            self.assertTrue(poll.poll(3000), "orphaned sender still holds the socket")
            db.execute("PRAGMA busy_timeout=2000")
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))

    def test_receiver_rejects_database_damage_even_with_a_matching_checksum(self):
        self.receive(self.wire)
        saved = self.path.stat().st_ino
        # Break a page unrelated to the conversations. Basic content checks
        # and the transport digest can both pass while SQLite is damaged.
        with contextlib.closing(sqlite3.connect(self.live, isolation_level=None)) as db:
            db.execute("CREATE TABLE extra(x)")
            page = db.execute("SELECT rootpage FROM sqlite_schema WHERE name='extra'").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
        out = io.BytesIO()
        with mock.patch.dict(os.environ, SHAREDBOX_T3_STREAM_CHECKSUM="1", SHAREDBOX_T3_VERIFY_ON_RECEIPT="1"):
            standby.export({}, self.owner, "oak", out)
        header, data = out.getvalue().split(b"\n", 1)
        body = bytearray(data[:-65])
        body[(page - 1) * size] = 0
        with self.assertRaisesRegex(standby.Refused, "database check"):
            self.receive(header + b"\n" + body + hashlib.sha256(body).hexdigest().encode() + b"\n")
        self.assertEqual(self.path.stat().st_ino, saved)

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

    def test_replacement_of_a_message_id_with_the_same_count_and_role_is_refused(self):
        with contextlib.closing(sqlite3.connect(self.live, isolation_level=None)) as db:
            db.execute("ALTER TABLE orchestration_v2_projection_messages ADD COLUMN message_id TEXT")
            for identity in ("original", "replacement"):
                db.execute("UPDATE orchestration_v2_projection_messages SET message_id=?", (identity,))
                out = io.BytesIO()
                standby.export({}, self.owner, "oak", out)
                if identity == "original":
                    self.receive(out.getvalue())
            with self.assertRaisesRegex(standby.Refused, "missing"):
                self.receive(out.getvalue())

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
            # The account sees the public permit but cannot read the private authority.
            cfg.update(SUCCESSOR_MODE="active")
            with mock.patch.object(standby, "export", return_value={"ok": True}), \
                    mock.patch.object(time, "clock_gettime", return_value=10):
                for main, until, ok in [("oak", 11, True), ("oak", 10, False), ("elm", 11, False)]:
                    lease = {"main": main, "epoch": 1, "until_mono": until}
                    with mock.patch.object(standby.sb, "read_json", return_value=lease):
                        self.assertEqual(standby.command(cfg, "export", "oak")["ok"], ok)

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
        folder.mkdir(mode=0o700, parents=True)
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
            # Manual rehearsal goes through its own CLI dispatch. A plain
            # integrity check must not report a successful writable restore.
            self.assertTrue(standby.command(cfg, "rehearse", "oak").get("rehearsed"))
            # A valid *different* database with an internally matching label
            # must never count as a drill of this scheduled capture.
            copy = standby.shutil.copy2
            def substitute(src, dst):
                copy(src, dst)
                with contextlib.closing(sqlite3.connect(dst, isolation_level=None)) as db:
                    db.execute("CREATE TABLE replacement(x)")
                tag = f"oak {dst.stat().st_mtime_ns} {backup.sha(str(dst))}"
                os.setxattr(dst, standby.LABEL, tag.encode())
            proc.stdout = io.BytesIO(self.wire)
            with mock.patch.object(standby.shutil, "copy2", side_effect=substitute):
                self.assertTrue(standby.command(cfg, "fetch", "oak").get("drill_failed"))
            self.assertFalse(list(folder.glob("drill-*")))
            self.assertEqual((folder / "statev2.sqlite").read_bytes(), self.wire.split(b"\n", 1)[1])
