"""Render the janitor's latest and interrupted disk counts with disposable account data."""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbadminaccounts  # noqa: E402
import sbadminowner  # noqa: E402
import sbboxpeople  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbwebowner  # noqa: E402
import sbwebusage  # noqa: E402


class DiskUsage(unittest.TestCase):
    def setUp(self):
        self.users = {"ada": {"uid": 2001}}
        self.usage = {"users": {}}
        self.enterContext(mock.patch.multiple(
            sb, read_json=lambda *_: self.usage, registry=lambda: {"users": self.users},
            friend_users=lambda: self.users, admin_users=lambda _: [sbboxpeople.ME.pw_name],
            box_load=lambda: {}, port_range=lambda *_: (1, 2)))

    def test_failed_counts_do_not_look_current_on_either_card_or_dashboard(self):
        self.enterContext(mock.patch.object(sbwebowner, "CF", False))
        self.enterContext(mock.patch.object(sbwebowner.sbwebstats, "metrics_tail", return_value=[]))
        self.enterContext(mock.patch.multiple(sbwebusage, live={"ada": {}}, here_name=lambda: "test",
                                               real_disk=lambda: None, next_restart=lambda: None,
                                               friend_limits=lambda _: {}))
        for disk, stale, expected in ((2 << 30, True, "2 GB (last known)"), (None, True, "unknown"),
                                      (0, False, "0 MB"), (3 << 30, False, "3 GB")):
            with self.subTest(disk=disk):
                over = disk is not None and disk > 1 << 30
                row = {"disk": disk, "budget": 1 << 30, "over": over}
                if stale:  # Older successful measurements predate the new fields.
                    row.update(disk_stale=True, disk_measured=123)
                self.usage["users"]["ada"] = row
                personal = sbwebusage.you_strip("ada", {}, {}, None).split("Your disk</h4>")[1]
                friends = sbwebowner.box_section()
                for view in (personal, friends):
                    self.assertIn(expected, view.replace("\u00a0", " "))
                self.assertEqual('class="bar"' in personal, not stale)
                self.assertEqual("over disk budget" in friends, over and not stale)
                live = sbwebusage.api_state()["rows"][0]
                self.assertEqual(live["disk_stale"], stale)
                self.assertEqual(live["disk_measured"], row.get("disk_measured"))
                self.assertEqual(live["over"], None if stale else over)

    def test_friends_and_admin_lists_distinguish_last_known_unknown_and_zero(self):
        self.users.update(ben={"uid": 2002}, cam={"uid": 2003})
        self.usage["users"].update(ada={"disk": 2 << 30, "disk_stale": True, "over": True},
                                   ben={"disk": None, "disk_stale": True}, cam={"disk": 0})
        with mock.patch.multiple(sbadminowner, last_active_map=lambda: {}, requests_list=lambda: []):
            response = sbadminowner.friends_list(sb.DEFAULTS)
        for command in ("friends", "admin"):
            output = io.StringIO()
            with self.subTest(command=command), redirect_stdout(output), \
                    mock.patch.object(sbboxpeople, "admin_request", return_value=response):
                if command == "friends":
                    sbboxpeople.cmd_friends(SimpleNamespace(action="list", args=[], json=False))
                else:
                    sbadminaccounts.cmd_list(sb.DEFAULTS, None)
                text = output.getvalue()
                self.assertIn("2 GB (last known)" if command == "friends" else "2.0G (last known)", text)
                self.assertIn("unknown", text)
                self.assertIn("0 MB" if command == "friends" else "0B", text)
                self.assertNotIn("over budget", text)
