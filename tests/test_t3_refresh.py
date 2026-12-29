"""Root may schedule a verified fetch only on the named standby, never promote it."""
import os
from pathlib import Path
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
        self.assertIn("--property=RuntimeMaxSec=2100", self.run.call_args.args[0])
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 1)
        r.refresh(self.cfg)
        argv = self.run.call_args.args[0]
        self.assertIn("--reuid=1200", argv)
        self.assertIn("--regid=1201", argv)
        self.assertIn("--no-new-privs", argv)
        self.assertIn("SHAREDBOX_PRIMARY_SNAPSHOT=1", argv)
        self.assertEqual(argv[-3:], ["copies", "fetch", "oak"])
        self.assertEqual(self.status()["state"], "saved")
        self.clock.return_value += 3599
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 2)
        self.clock.return_value += 1
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 3)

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
        self.run.side_effect = [SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]
        r.refresh(self.cfg)
        self.assertEqual(self.status()["notified"], 100000)
        self.assertIn("could not", self.run.call_args.kwargs["input"])
        self.run.side_effect = None
        self.clock.return_value += 1199
        r.schedule(self.cfg)
        self.assertEqual(self.run.call_count, 3)
        self.clock.return_value += 1
        r.schedule(self.cfg)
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
        self.clock.return_value += r.LIMIT + 1
        self.assertEqual(self.status()["state"], "failed")
        r.schedule(self.cfg)
        self.ip.return_value = "100.64.0.3"
        r.refresh(self.cfg)
        self.assertEqual(self.status()["state"], "failed")
        self.assertFalse(any("fetch" in call.args[0] for call in self.run.call_args_list))

    def test_only_recent_reports_for_this_main_count_and_local_file_is_rechecked(self):
        import sbfed
        r.schedule(self.cfg)
        r.refresh(self.cfg)
        with mock.patch.object(sb, "disk_free", return_value=(100 * 10**9, 40 * 10**9)), \
                mock.patch.object(sb, "nix_settings", return_value={}), mock.patch.object(sb, "t3_box_version", return_value="1.2.3"):
            report = r.report(self.cfg, "elm", self.clock())
            self.assertEqual(report, {"source": "oak", "saved": 100000, "locked": False, "free_gb": 40, "t3": "1.2.3"})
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
