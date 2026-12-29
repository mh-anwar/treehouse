"""A throwaway parent, a fake SSH connection and the real box and T3 command builders."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
import sbtell as tell  # noqa: E402

BOXES = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}


class Tell(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=sbtestenv.TMP))
        self.base = self.home / "second" / ".t3"
        self.box = sbtestenv.load_box()
        self.enterContext(mock.patch.object(self.box, "ME", mock.Mock(pw_dir=str(self.home), pw_uid=os.getuid())))
        self.enterContext(mock.patch.dict(os.environ, SSH_CONNECTION="100.64.0.2 1234 100.64.0.1 22"))
        self.awake = self.enterContext(mock.patch.object(self.box, "awake", return_value=True))
        self.run = self.enterContext(mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, '{"delivery":"queued","threadId":"parent-private"}', "")))
        (self.base / "userdata").mkdir(parents=True)
        self.db = self.enterContext(contextlib.closing(sqlite3.connect(self.base / "userdata/statev2.sqlite")))
        self.db.executescript("""
            CREATE TABLE projection_projects (project_id, title, workspace_root, deleted_at);
            INSERT INTO projection_projects VALUES ('p', 'Project', '/home/ada/shop', NULL);
            CREATE TABLE orchestration_v2_projection_threads
                (thread_id, title, project_id, payload_json, archived_at, deleted_at);
            INSERT INTO orchestration_v2_projection_threads VALUES ('parent-private', 'Parent', 'p', '{}', NULL, NULL);
            CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id, status);
        """)
        self.note = tell.note("birchbox", "oakbox", "parent-private", str(self.base))
        self.key = re.search(r"birchbox\.([a-f0-9]{48})", self.note)[1]

    def receive(self, text="Progress", **extra):
        return tell.receive(io.StringIO(json.dumps({"key": self.key, "text": text, **extra})), BOXES)

    def test_cli_to_portal_and_back(self):
        text = "--fresh $(touch nope)\n' ; echo danger"
        parser = self.box.build_parser()

        def ssh(peer, cmd, payload, timeout):
            self.assertEqual((peer, cmd), ("birchbox", "box _portal t3-tell"))
            self.assertEqual(json.loads(payload), {"key": self.key, "text": text})
            portal = parser.parse_args(["_portal", "t3-tell"])
            with mock.patch("sys.stdin", io.StringIO(payload)), contextlib.redirect_stdout(io.StringIO()) as out:
                portal.fn(portal)
            return json.loads(out.getvalue())

        with mock.patch.object(self.box, "fed_send_json", side_effect=ssh), mock.patch.object(self.box.sb, "boxes", return_value=BOXES):
            cli = parser.parse_args(["t3", "tell", "--json"])
            for _ in range(2):  # lost acknowledgement
                with mock.patch("sys.stdin", io.StringIO(f"birchbox.{self.key}\n{text}\n")), contextlib.redirect_stdout(io.StringIO()) as out:
                    cli.fn(cli)
                self.assertEqual(json.loads(out.getvalue()), tell.result("queued"))
        self.run.assert_called_once()
        args, kw = self.run.call_args
        self.assertEqual(args[0], ["t3", "thread", "send", "parent-private", "-", "--json", "--base-dir", str(self.base)])
        self.assertFalse(kw.get("shell"))
        self.assertIn("delegate on oakbox", kw["input"])
        self.assertTrue(kw["input"].endswith("> " + text.replace("\n", "\n> ")))
        self.assertNotIn("parent-private", self.note)
        self.assertNotIn(str(self.home), self.note)
        self.assertNotIn(self.key.encode(), tell.database().read_bytes())
        self.assertNotIn(b"danger", tell.database().read_bytes())
        self.assertEqual(tell.database().parent.stat().st_mode & 0o777, 0o700)

    def test_bound_to_start_worker_account_and_expiry(self):
        self.assertNotIn(self.key, tell.note("birchbox", "oakbox", "parent-private", str(self.base)))
        self.assertEqual(self.receive(thread="another"), tell.result("invalid"))
        self.assertEqual(self.receive(key="0" * 48), tell.result("invalid"))
        with mock.patch.dict(os.environ, SSH_CONNECTION="100.64.0.3 1234 100.64.0.1 22"):
            self.assertEqual(self.receive(), tell.result("invalid"))
        with mock.patch.object(tell, "database", return_value=self.home / "another-account"):
            self.assertEqual(self.receive(), tell.result("invalid"))
        with mock.patch("time.time", return_value=tell.time.time() + tell.TTL + 1):
            self.assertEqual(self.receive(), tell.result("invalid"))
        self.run.assert_not_called()

    def test_invalid_or_oversize_input(self):
        for raw in ("", "null", "[]", "{", "[" * 2000, "{}" + " " * 17000):
            self.assertEqual(tell.receive(io.StringIO(raw), BOXES), tell.result("invalid"))
        for bad in ("", "\n", "a\x00b", "x" * (tell.MAX_TEXT + 1), [], "\ud800"):
            self.assertEqual(self.receive(bad), tell.result("text"))
        self.run.assert_not_called()

    def test_busy_database_does_not_use_up_the_hook_deadline(self):
        import time
        with contextlib.closing(sqlite3.connect(tell.database())) as db:
            db.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            self.assertEqual(tell.try_note("birchbox", "oakbox", "parent-private", str(self.base)), "")
            self.assertLess(time.monotonic() - start, 0.5)

    def test_definite_refusals_are_retryable_and_cost_no_quota(self):
        sent = self.run.return_value
        self.run.side_effect = [subprocess.CompletedProcess([], 1, "", "ServerOwnsDatabaseError"),
                                FileNotFoundError("t3"), sent]
        with mock.patch.object(tell, "PER_START", 1):
            for reason in ("version", "missing"):
                self.assertEqual(self.receive()["status"], reason)
            self.assertEqual(self.receive(), tell.result("queued"))
        self.assertEqual(self.run.call_count, 3)

    def test_other_t3_failures_remain_uncertain(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, "", "Lost connection")
        for _ in range(2):
            self.assertEqual(self.receive(), tell.result("unknown"))
        self.run.assert_called_once()

    def test_address_goes_in_a_private_file_only(self):
        for word in ("mktemp", "600", "file tool", "box t3 tell <", "rm -f"):
            self.assertIn(word, self.note)
        line = next(line for line in self.note.splitlines() if self.key in line)
        self.assertEqual(line, "birchbox." + self.key)
        self.assertNotIn("<<", self.note)

    def test_a_delimiter_inside_an_update_is_data(self):
        self.assertNotIn("END_UPDATE", self.note)
        text = "Done\nEND_UPDATE\necho unexpected"
        self.assertEqual(self.receive(text), tell.result("queued"))
        self.assertIn("> END_UPDATE\n> echo unexpected", self.run.call_args.kwargs["input"])

    def test_mask_before_ssh_and_on_receipt_and_keep_unicode(self):
        chars = "\U0001f469\u200d\U0001f4bb\u00a0done"
        text = f"token: expired already\nsecret: missing in CI\n{chars}\npassword=notreal"
        with mock.patch.object(self.box, "fed_send_json", return_value={"status": "queued"}) as ssh:
            self.assertTrue(tell.send(io.StringIO(f"birchbox.{self.key}\n{text}"))["ok"])
            sent = json.loads(ssh.call_args.args[2])["text"]
        self.assertTrue(self.receive(text)["ok"])
        for body in (sent, self.run.call_args.kwargs["input"]):
            self.assertIn(chars, body)
            self.assertIn("already", body)
            self.assertIn("in CI", body)
            self.assertIn("[masked]", body)
            self.assertNotIn("notreal", body)

    def test_bad_utf8_is_an_input_error(self):
        for data in (b"\xff", f"birchbox.{self.key}\n".encode() + b"\xff"):
            for errors in ("strict", "surrogateescape"):
                with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors=errors) as f:
                    self.assertEqual(tell.send(f), tell.result("text"))
        with io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8") as f:
            self.assertEqual(tell.receive(f, BOXES), tell.result("text"))
        self.run.assert_not_called()

    def test_parent_limit_spans_keys_and_is_scoped_to_thread_and_base(self):
        def issue(thread="parent-private", base=self.base):
            note = tell.note("birchbox", "oakbox", thread, str(base))
            return re.search(r"birchbox\.([a-f0-9]{48})", note)[1]

        for _ in range(2):
            key = issue()
            for i in range(6):
                self.assertTrue(self.receive(str(i), key=key)["ok"])
        self.assertEqual(self.receive(), tell.result("limit"))
        self.assertIn("minute", tell.result("limit")["error"])
        self.assertTrue(self.receive("0", key=key)["ok"])
        with mock.patch.object(self.box, "thread_row", return_value=True), mock.patch.object(self.box, "rows", return_value=[]):
            self.assertTrue(self.receive(key=issue("other"))["ok"])
            self.assertTrue(self.receive(key=issue(base=self.home))["ok"])
        with mock.patch("time.time", return_value=tell.time.time() + 61):
            self.assertTrue(self.receive()["ok"])

    def test_sleep_then_waiting_then_finished(self):
        self.awake.return_value = False
        self.assertEqual(self.receive(), tell.result("asleep"))
        self.awake.return_value = True
        self.db.executescript("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('parent-private','pending');")
        self.assertEqual(self.receive(), tell.result("waiting"))
        self.run.assert_not_called()
        self.db.executescript("UPDATE orchestration_v2_projection_runtime_requests SET status='resolved';")
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"delivery":"started"}', "")
        self.assertEqual(self.receive(), tell.result("sent"))
        self.run.assert_called_once()

    def test_deleted_or_archived_never_starts_another_thread(self):
        for col in ("deleted_at", "archived_at"):
            self.db.executescript(f"UPDATE orchestration_v2_projection_threads SET deleted_at=NULL, {col}=1;")
            self.assertEqual(self.receive(col), tell.result("gone"))
        self.run.assert_not_called()

    def test_in_flight_or_uncertain_send_never_repeats(self):
        def timeout(*args, **kwargs):
            self.assertEqual(self.receive(), tell.result("unknown"))
            raise subprocess.TimeoutExpired("t3", 120)
        self.run.side_effect = timeout
        self.assertEqual(self.receive(), tell.result("unknown"))
        self.assertEqual(self.receive(), tell.result("unknown"))
        self.run.assert_called_once()

    def test_rate_limits_and_replays(self):
        for i in range(tell.PER_MINUTE):
            self.assertTrue(self.receive(str(i))["ok"])
        self.assertEqual(self.receive(), tell.result("limit"))
        self.assertEqual(self.receive("0"), tell.result("queued"))
        with mock.patch("time.time", return_value=tell.time.time() + 61):
            self.assertTrue(self.receive()["ok"])
        with mock.patch.object(tell, "PER_START", tell.PER_MINUTE + 1):
            self.assertEqual(self.receive("One more"), tell.result("full"))

    def test_worker_only_advertises_a_confirmed_path_back(self):
        parser = self.box.build_parser()
        cmd = parser.parse_args(["_route-info", "birchbox"])
        self.enterContext(mock.patch.object(self.box.sb, "boxes", return_value=BOXES))
        self.enterContext(mock.patch("sbplace.route_info", return_value={"v": 1}))
        self.enterContext(mock.patch("sbplace.World.dest", return_value="birchbox"))
        for reachable, pin, expected in ((True, None, False), (False, ["pin"], False), (True, ["pin"], True)):
            with mock.patch("sbmulti.ssh_ok", return_value=reachable), mock.patch.object(self.box, "fed_pinned", return_value=pin):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    cmd.fn(cmd)
                self.assertIs(json.loads(out.getvalue())["tell"], expected)

    def test_unconfirmed_links_old_version_and_no_reply(self):
        for reply, status in (({}, "offline"), ({"error": "unknown action"}, "old"),
                              ({"error": "no answer"}, "offline"), ({"error": "private detail"}, "link")):
            with mock.patch.object(self.box, "fed_send_json", return_value=reply):
                self.assertEqual(tell.send(io.StringIO(f"birchbox.{self.key}\nProgress")), tell.result(status))
        with mock.patch.object(self.box, "fed_pinned", return_value=None):
            self.assertEqual(tell.send(io.StringIO(f"birchbox.{self.key}\nProgress")), tell.result("link"))
        self.run.assert_not_called()
