"""Local standby selection on an unconfigured, joined or upgraded site."""
import os
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbcopysetup as setup  # noqa: E402


class CopySetup(unittest.TestCase):
    def setUp(self):
        import sbadmincore
        self.cfg = {"BOXES": "oak=100.64.0.1 elm=100.64.0.2", "BOX_ROLE": "secondary"}
        self.enterContext(mock.patch.object(sbadmincore, "fed_me", return_value="elm"))
        self.enterContext(mock.patch.object(setup.sb, "owner_account", return_value=SimpleNamespace(pw_name="ada", pw_uid=1000)))
        self.enterContext(mock.patch.object(setup.sb, "tailscale_ip4", return_value="100.64.0.2"))
        self.enterContext(mock.patch.object(setup.sb, "log_event"))
        self.enterContext(mock.patch.object(setup.sb, "load_config", return_value=self.cfg))
        self.fixed = self.enterContext(mock.patch.object(setup.sb, "nix_settings", return_value={}))
        self.write = self.enterContext(mock.patch.object(setup.sb, "set_config", side_effect=self.cfg.update))
        self.main = self.enterContext(mock.patch.object(setup.sbt3refresh, "confirmed_main", return_value="oak"))
        self.schedule = self.enterContext(mock.patch.object(setup.sbt3refresh, "schedule"))

    def test_no_implicit_selection_or_override(self):
        for cfg, who, name in [({}, "ada", "oak"), (self.cfg, "bob", "oak"), (self.cfg, "ada", "elm"),
                               (dict(self.cfg, BOX_ROLE="primary"), "ada", "oak"),
                               (dict(self.cfg, SUCCESSOR_MODE="active"), "ada", "oak")]:
            self.assertFalse(setup.configure(cfg, who, True, name)["ok"])
        self.main.return_value = ""
        self.assertFalse(setup.configure(self.cfg, "ada", True, "oak")["ok"])
        self.fixed.return_value = {"SUCCESSOR_COPIES": "on"}
        self.assertFalse(setup.configure(self.cfg, "ada", False, "")["ok"])
        self.write.assert_not_called()
        self.schedule.assert_not_called()

    def test_refresh_uses_existing_selection_only_and_does_not_change_settings(self):
        self.assertFalse(setup.refresh(self.cfg, "bob", "")["ok"])
        self.assertFalse(setup.refresh(self.cfg, "ada", "oak")["ok"])
        self.schedule.assert_not_called()
        for state in ("off", "recent", "busy", "failed", "started"):
            self.schedule.return_value = state
            self.assertEqual(setup.refresh(self.cfg, "ada", "")["ok"], state == "started")
            self.schedule.assert_called_with(self.cfg, requested=True)
        self.write.assert_not_called()

    def test_enable_then_disable_while_main_is_down(self):
        self.assertTrue(setup.configure(self.cfg, "ada", True, "oak")["ok"])
        self.assertEqual(setup.sbt3refresh.target(self.cfg), "elm")
        self.main.return_value = ""
        self.assertTrue(setup.configure(self.cfg, "ada", False, "")["ok"])
        self.assertEqual(setup.sbt3refresh.target(self.cfg), "")
        self.schedule.assert_called_once()


class HistoryCard(unittest.TestCase):
    def test_remote_history_and_drill_expire_separately(self):
        import sbwebmachines as web
        now = 200000
        item = {"source": "oak", "ts": now, "saved": now - 90, "drill": {"ok": True, "capture": now - 7200}}
        with mock.patch.object(web, "CFG", {}), mock.patch.object(web, "is_main", return_value=True), \
                mock.patch.object(web, "BOX_LIST", [("oak", ""), ("elm", "")]), \
                mock.patch.object(web, "here_name", return_value="oak"), mock.patch.object(web.time, "time", return_value=now), \
                mock.patch.object(web, "joins_view", return_value={"histories": {"elm": item}}):
            self.assertIn("elm saved T3 history 1m ago (restore test passed for the copy from 2h ago)", web.history_summary(now))
            item["drill"]["capture"] = now - 100000
            self.assertIn("no recent restore test", web.history_summary(now))
            self.assertIn("No standby", web.history_summary(now + 1801))
            item["source"] = "elsewhere"
            self.assertIn("No standby", web.history_summary(now))
