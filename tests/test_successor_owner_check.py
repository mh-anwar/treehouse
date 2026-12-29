"""Long saved-history scans stay out of the privileged request queue and never qualify a different hub."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbadminsuccessor as admin  # noqa: E402
import sbboxsuccessor as cli  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbt3snapshot as snapshot  # noqa: E402


class OwnerCheck(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(sb.DEFAULTS, BOXES="elm=100.64.0.1 oak=100.64.0.2")
        self.state = {"ok": True, "me": "elm", "main": "oak", "epoch": 1, "mode": "watch", "copies": "on",
                      "role_locked": False, "order": ["elm"], "witness": "https://example.net",
                      "watching": {"last_s": 2}, "ineligible": {},
                      "standby_histories": {"elm": {"saved": 100, "drill": {"ok": True}}}}
        self.req = {"action": "successor", "op": "test"}
        self.enterContext(mock.patch.object(sb, "owner_account", return_value=SimpleNamespace(pw_uid=1101, pw_name="ada")))
        self.enterContext(mock.patch.object(admin, "fed_me", return_value="elm"))
        self.enterContext(mock.patch.object(admin, "successor_status", side_effect=lambda cfg: dict(self.state)))
        self.enterContext(mock.patch.object(admin.glob, "glob", return_value=[]))
        self.enterContext(mock.patch.object(cli, "CFG", self.cfg))
        self.ask = self.enterContext(mock.patch.object(cli, "admin_request", side_effect=self.request))

    def request(self, req, timeout):
        self.assertEqual(timeout, 60)
        return admin.successor_action(self.cfg, req, "ada")

    def test_pending_response_never_passes_and_cannot_accept_claimed_results(self):
        with mock.patch.object(admin.sbt3refresh, "locally_verified", return_value=False) as verify:
            req = dict(self.req, owner_checks_history=True, ready=True, local_standby_verified=True)
            pending = self.request(req, 60)
            self.assertFalse(pending["ready"])
            self.assertTrue(pending["history_pending"])
            verify.assert_not_called()
            other = admin.successor_action(self.cfg, req, "someone-else")
            self.assertNotIn("history_pending", other)
            self.assertFalse(other["status"]["local_standby_verified"])
            verify.assert_called_once()

    def test_owner_reads_the_selected_backup_outside_the_admin_request(self):
        self.state.update(me="oak", main="oak")
        with mock.patch.object(snapshot, "owner_copy", return_value={"state": "ok", "age_s": 43}) as check:
            result = cli._owner_test(self.req)
        check.assert_called_once_with(self.cfg, timeout=900)
        self.assertGreaterEqual(result["status"]["t3_snapshot"]["age_s"], 43)
        self.assertEqual(self.ask.call_count, 2)
        self.assertNotIn("history_pending", result)
        self.assertFalse(result["ready"])  # watching still cannot promote a machine

    def test_owner_standby_timeout_busy_and_success_are_distinct(self):
        for data, code, expected in [({"busy": True}, 1, "busy"), ({}, 1, "failed"),
                                     ({"state": "ok", "ok": True, "machine": "oak", "age_s": 44}, 0, "ok")]:
            with mock.patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], code, json.dumps(data))) as run:
                result = cli._owner_test(self.req)
            self.assertEqual(run.call_args.kwargs["timeout"], 900)
            self.assertEqual(run.call_args.args[0][-4:], ["copies", "check", "oak", "--json"])
            self.assertEqual(result["status"]["standby_check"]["state"], expected)
            self.assertEqual(result["status"]["local_standby_verified"], expected == "ok")
        with mock.patch.object(cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("check", 900)):
            result = cli._owner_test(self.req)
            self.assertEqual(result["status"]["standby_check"]["state"], "timeout")
            self.assertFalse(result["ready"])

    def test_replacement_during_check_never_inherits_the_previous_pass(self):
        def replaced(main, timeout):
            self.state["standby_histories"]["elm"]["saved"] += 1
            return {"state": "ok"}
        with mock.patch.object(cli, "_check_standby", side_effect=replaced):
            result = cli._owner_test(self.req)
        self.assertFalse(result["ready"])
        self.assertFalse(result["status"]["local_standby_verified"])
        self.assertIn(snapshot.REASONS["switched"], result["issues"])

    def test_copy_expiring_during_a_slow_check_is_stale(self):
        with mock.patch.object(cli, "_check_standby", return_value={"state": "ok", "age_s": 7100}), \
                mock.patch.object(cli.time, "monotonic", side_effect=[0, 121]):
            result = cli._owner_test(self.req)
        self.assertEqual(result["status"]["standby_check"], {"state": "stale", "age_s": 7221})
        self.assertFalse(result["status"]["local_standby_verified"])
