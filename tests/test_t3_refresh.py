"""Root may schedule a verified fetch only on the named standby, never promote it."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbadmincore as admin  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbt3refresh as r  # noqa: E402


class Refresh(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(sys.modules, sbadmincore=admin))
        import sbadminjoin
        self.book = self.enterContext(mock.patch.object(sbadminjoin, "book_load", return_value={"main": "oak"}))
        self.followed = self.enterContext(mock.patch.object(sbadminjoin, "main_followed", return_value=("oak", "")))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(r, "STATE", str(Path(folder) / "copies.json")))
        self.cfg = {"BOXES": "oak=100.64.0.1 elm=100.64.0.2 ash=100.64.0.3", "BOX_ROLE": "secondary",
                    "SUCCESSOR_COPIES": "on", "SUCCESSOR_STANDBY": "elm"}
        self.me = self.enterContext(mock.patch.object(admin, "fed_me", return_value="elm"))
        self.ip = self.enterContext(mock.patch.object(sb, "tailscale_ip4", return_value="100.64.0.2"))
        self.clock = self.enterContext(mock.patch.object(r.time, "time", return_value=100000))
        self.docs = {"oak": {"role": "primary", "ts": 100000}}
        self.enterContext(mock.patch.object(admin, "fed_state", return_value={"docs": self.docs}))
        self.enterContext(mock.patch.object(admin, "handover_state", return_value={}))
        self.owner = self.enterContext(mock.patch.object(sb, "owner_account",
                                       return_value=SimpleNamespace(pw_uid=1200, pw_gid=1201)))
        self.run = self.enterContext(mock.patch.object(r.subprocess, "run", return_value=SimpleNamespace(returncode=0)))

    def status(self):
        return r.status(self.cfg, self.clock())

    def slow_fetch(self, code=0, *, duration=1500):
        # Model the same timeout as the real subprocess. Scheduling and alert delivery are immediate.
        def run(argv, **kwargs):
            if "fetch" in argv:
                self.clock.return_value += min(duration, kwargs["timeout"])
                if duration > kwargs["timeout"]:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                self.assertEqual(self.status()["state"], "running")
                return SimpleNamespace(returncode=code)
            return self.run.return_value

        self.run.side_effect = run
        try:
            r.refresh(self.cfg)
        finally:
            self.run.side_effect = None

    def retry_after_cooldown(self, *, requested=False):
        self.clock.return_value += 1199
        for manual in (requested, not requested):
            self.assertEqual(r.schedule(self.cfg, requested=manual), "recent")
        self.clock.return_value += 1
        self.docs["oak"]["ts"] = self.clock()
        self.assertEqual(r.schedule(self.cfg, requested=requested), "started")

    def test_never_guesses_a_destination_on_install_join_upgrade_or_takeover(self):
        for cfg in [{}, {"SUCCESSOR_COPIES": "on"}, dict(self.cfg, SUCCESSOR_STANDBY="removed"),
                    dict(self.cfg, SUCCESSOR_COPIES="off"), dict(self.cfg, SUCCESSOR_STANDBY="ash"),
                    dict(self.cfg, BOX_ROLE="primary")]:
            r.schedule(cfg)
        self.run.assert_not_called()
        self.assertFalse(Path(r.STATE).exists())

    def test_follows_the_only_current_main_at_the_backup_rate_as_owner(self):
        r.schedule(self.cfg)
        self.assertEqual(self.status()["state"], "running")
        # A 29-minute transfer and 12 minutes of checks must fit both the
        # owner process and the enclosing service. Neither alters capture time.
        service = next(arg for arg in self.run.call_args.args[0] if "RuntimeMaxSec=" in arg)
        self.assertGreater(int(service.rsplit("=", 1)[1]), 41 * 60)
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 1)
        self.slow_fetch(duration=41 * 60)
        argv = self.run.call_args.args[0]
        self.assertIn("--reuid=1200", argv)
        self.assertIn("--regid=1201", argv)
        self.assertIn("--no-new-privs", argv)
        self.assertIn("SHAREDBOX_PRIMARY_SNAPSHOT=1", argv)
        self.assertEqual(argv[-3:], ["copies", "fetch", "oak"])
        self.assertEqual(self.status()["state"], "saved")
        self.assertEqual(self.status()["saved"], 100000)
        self.clock.return_value = 103599  # The hourly cadence still starts at capture.
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 2)
        self.clock.return_value += 1
        self.assertEqual(r.schedule(self.cfg), "recent")  # 19 minutes since verification finished.
        self.clock.return_value += 60
        self.assertEqual(r.schedule(self.cfg), "started")

    def test_no_automatic_copy_before_roster_has_selected_a_main(self):
        self.book.return_value = {}
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        self.assertEqual(self.status()["state"], "failed")
        self.assertFalse(any("fetch" in call.args[0] for call in self.run.call_args_list))

    def test_single_claim_cannot_replace_the_main_we_follow(self):
        self.followed.return_value = ("ash", "")
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        self.assertEqual(self.status()["state"], "failed")
        self.assertFalse(any("fetch" in call.args[0] for call in self.run.call_args_list))

    def test_conflicts_expired_rosters_and_handover_never_fetch(self):
        for docs in [{}, {"oak": {"role": "primary", "ts": 97000}},
                     {"oak": dict(self.docs["oak"], handover={"pending": True})},
                     dict(self.docs, ash=dict(self.docs["oak"]))]:
            Path(r.STATE).unlink(missing_ok=True)
            self.run.reset_mock()
            with mock.patch.object(admin, "fed_state", return_value={"docs": docs}):
                r.schedule(self.cfg)
                r.refresh(self.cfg)
            self.assertEqual(self.status()["state"], "failed")
            self.assertEqual(self.run.call_count, 2)
            self.assertEqual(self.run.call_args.args[0][-1], "emergency")

    def test_failed_fetch_is_rate_limited_alerts_once_and_clears_on_success(self):
        r.schedule(self.cfg)
        self.slow_fetch(r.sbt3standby.TRANSFER_TIMEOUT)
        self.assertIn("30 minutes", self.status()["error"])
        self.assertEqual(self.status()["notified"], self.clock())
        self.assertIn("could not", self.run.call_args.kwargs["input"])
        self.retry_after_cooldown()
        self.owner.return_value = None
        r.refresh(self.cfg)
        self.assertEqual(self.run.call_count, 4)
        self.clock.return_value += 1200
        self.docs["oak"]["ts"] = self.clock()
        self.owner.return_value = SimpleNamespace(pw_uid=1200, pw_gid=1201)
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        self.assertNotIn("notified", self.status())
        self.assertEqual(self.status()["state"], "saved")
        self.clock.return_value += 7201
        self.assertEqual(self.status()["state"], "stale")

    def test_worker_rechecks_local_address_and_survives_interruption(self):
        r.schedule(self.cfg)
        self.clock.return_value += r.LIMIT - 1
        self.assertEqual(r.schedule(self.cfg, requested=True), "busy")
        self.clock.return_value += 1
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(r.schedule(self.cfg), "recent")
        self.retry_after_cooldown(requested=True)
        self.assertEqual(sum(call.args[0][-1] == "emergency" for call in self.run.call_args_list), 1)
        self.ip.return_value = "100.64.0.3"
        r.refresh(self.cfg)
        self.assertEqual(self.status()["state"], "failed")
        self.assertFalse(any("fetch" in call.args[0] for call in self.run.call_args_list))

    def test_interrupted_upgrade_uses_the_deadline_of_the_original_service(self):
        sb.write_json(r.STATE, {"state": "running", "standby": "elm", "attempt": self.clock()})
        self.clock.return_value += 2100
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(r.schedule(self.cfg), "recent")
        self.retry_after_cooldown()
        self.slow_fetch(duration=24 * 3600)
        self.assertEqual(self.status()["state"], "failed")
        self.assertNotIn("saved", self.status())
        self.assertIn("time", self.status()["error"])
        self.assertLess(self.clock() - self.status()["attempt"], r.LIMIT)
        self.retry_after_cooldown()

    def test_late_worker_keeps_its_slot_until_publication(self):
        # A delayed worker can still be publishing when the deadline passes.
        # A concurrent refresh must not replace the record under it.
        def finish_late(argv, **kwargs):
            if "fetch" in argv:
                self.clock.return_value += r.LIMIT
                self.assertEqual(r.schedule(self.cfg, requested=True), "busy")
            return SimpleNamespace(returncode=0)

        r.schedule(self.cfg)
        self.run.side_effect = finish_late
        r.refresh(self.cfg)
        self.assertEqual(self.status()["saved"], 100000)
        self.assertEqual(r.schedule(self.cfg, requested=True), "recent")

    def test_only_recent_reports_for_this_main_count_and_local_file_is_rechecked(self):
        import sbfed
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        with mock.patch.object(sb, "disk_free", return_value=(100 * 10**9, 40 * 10**9)), \
                mock.patch.object(sb, "nix_settings", return_value={}), mock.patch.object(sb, "t3_box_version", return_value="1.2.3"):
            report = r.report(self.cfg, "elm", self.clock())
            self.assertEqual(report, {"source": "oak", "saved": 100000, "locked": False, "free_gb": 40, "t3": "1.2.3",
                                      "drill": {"capture": 100000, "ok": True}})
            roster = sbfed.build_roster("elm", "secondary", {}, 1, self.clock(), machines={"t3_copy": report})
            self.assertTrue(r.evidence(self.cfg, "oak", roster, self.clock()))
            self.assertFalse(r.evidence(self.cfg, "ash", roster, self.clock()))
            self.assertFalse(r.evidence(self.cfg, "oak", roster, self.clock() + 1801))
            for bad in [dict(report, saved=100001), dict(report, saved=1), dict(report, free_gb="oops")]:
                self.assertFalse(r.evidence(self.cfg, "oak", dict(roster, t3_copy=bad), self.clock()))
            self.assertFalse(r.locally_verified(self.cfg, "elm", "ash"))
            self.assertTrue(r.locally_verified(self.cfg, "elm", "oak"))
            self.assertEqual(self.run.call_args.args[0][-3:], ["copies", "check", "oak"])
            self.run.return_value.returncode = 1
            self.assertFalse(r.locally_verified(self.cfg, "elm", "oak"))

    def test_standby_checks_the_hub_history_instead_of_its_empty_local_t3(self):
        import sbadminsuccessor as successor
        st = {"me": "elm", "mode": "watch", "main": "oak", "order": ["elm"], "role_locked": False,
              "witness": "https://example.net", "watching": {"last_s": 4}, "ineligible": {}, "copies": "on",
              "standby_histories": {"elm": {"saved": self.clock()}}}
        with mock.patch.object(successor, "successor_status", return_value=st), \
                mock.patch.object(successor.glob, "glob", return_value=[]), \
                mock.patch.object(successor.sbt3snapshot, "owner_copy") as local, \
                mock.patch.object(r, "locally_verified", return_value=False) as check:
            result = successor.successor_test(self.cfg)
            check.assert_called_once_with(self.cfg, "elm", "oak")
            local.assert_not_called()
            self.assertIn("failed its file check", str(result["issues"]))
            self.assertFalse(result["ready"])

    def test_existing_standby_runs_one_daily_drill_and_repeats_on_source_change(self):
        sb.write_json(r.STATE, {"state": "saved", "saved": 90000, "attempt": 90000,
                                "source": "oak", "standby": "elm"})

        def refresh():
            self.docs[next(iter(self.docs))]["ts"] = self.clock()
            r.schedule(self.cfg)
            r.refresh(self.cfg)
            return "SHAREDBOX_REHEARSE_AFTER_FETCH=1" in self.run.call_args.args[0]

        self.assertTrue(refresh())
        self.clock.return_value += 3600
        self.assertFalse(refresh())
        self.assertEqual(self.status()["drill"], {"capture": 100000, "ok": True})
        self.clock.return_value += 23 * 3600
        self.assertTrue(refresh())
        self.clock.return_value += 3600
        self.docs["ash"] = self.docs.pop("oak")
        self.book.return_value = {"main": "ash"}
        self.followed.return_value = ("ash", "")
        self.assertTrue(refresh())
        self.assertEqual(self.status()["source"], "ash")
        self.assertEqual(self.status()["drill"]["capture"], self.clock())

    def test_extra_drill_never_races_scheduled_work_or_bypasses_source_check(self):
        with sb.file_lock(r.STATE + ".lock", wait=0):
            self.assertEqual(r.schedule(self.cfg, requested=True), "busy")
        self.run.assert_not_called()
        r.schedule(self.cfg)
        self.slow_fetch()
        self.retry_after_cooldown(requested=True)
        capture = self.clock()
        self.assertEqual(r.schedule(self.cfg), "busy")
        self.assertEqual(r.schedule(self.cfg, requested=True), "busy")
        r.refresh(self.cfg)
        self.assertIn("SHAREDBOX_REHEARSE_AFTER_FETCH=1", self.run.call_args.args[0])
        self.assertEqual(self.status()["drill"], {"capture": self.clock(), "ok": True})
        self.clock.return_value += 1200
        self.assertEqual(r.schedule(self.cfg, requested=True), "started")
        self.book.return_value = {}
        r.refresh(self.cfg)
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(self.status()["saved"], capture)

    def test_busy_is_deferred_without_alert_or_overwriting_last_capture(self):
        r.schedule(self.cfg)
        self.slow_fetch(r.sbt3standby.BUSY)
        self.assertEqual(self.status()["state"], "deferred")
        self.assertNotIn("drill", self.status())
        self.assertNotIn("saved", self.status())
        self.assertEqual(self.run.call_count, 2)
        self.retry_after_cooldown(requested=True)

    def test_restore_failure_keeps_transfer_and_retries_at_next_backup(self):
        r.schedule(self.cfg)
        self.run.side_effect = [SimpleNamespace(returncode=r.sbt3standby.DRILL_FAILED),
                                SimpleNamespace(returncode=0)]
        r.refresh(self.cfg)
        self.assertEqual(self.status()["saved"], 100000)
        self.assertEqual(self.status()["drill"], {"capture": 100000, "ok": False})
        self.assertIn("restore drill failed", self.run.call_args.kwargs["input"])
        self.run.side_effect = None
        self.clock.return_value += 3600
        self.docs["oak"]["ts"] = self.clock()
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        self.assertIn("SHAREDBOX_REHEARSE_AFTER_FETCH=1", self.run.call_args.args[0])
        self.assertTrue(self.status()["drill"]["ok"])
        self.assertNotIn("error", self.status())
        self.assertNotIn("notified", self.status())
