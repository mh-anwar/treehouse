"""The owner account's link pass writes down which machines answer: without it everything meant for "the other machines" went
nowhere, for weeks, with no error. Sign-ins are never copied by it, and who shares a subscription stays as chosen."""
import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402

BOXES = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}


class Pass(unittest.TestCase):
    def setUp(self):
        sbtestenv.load_box()
        self.f, self.core = importlib.import_module("sbboxfed"), importlib.import_module("sbboxcore")
        path = os.path.join(tempfile.mkdtemp(dir=sbtestenv.TMP), "boxes-state.json")
        self.up, self.asked, self.slow = {"oakbox"}, [], set()

        def ssh(m, cmd, *a, **k):
            if m in self.slow:
                raise subprocess.TimeoutExpired(["ssh", m, cmd], k.get("timeout", 20))
            return types.SimpleNamespace(returncode=0 if m in self.up else 255)
        for obj, name, value in (
                (self.f, "FED_STATE", path), (self.core, "FED_STATE", path), (sb, "boxes", lambda c: BOXES),
                (self.f, "fed_ssh", ssh), (self.core, "fed_ssh", ssh),
                (self.f, "fed_remote_json", lambda m, cmd, *a, **k: self.asked.append(cmd) or {
                    "logins": {"claude": {"ok": True}}, "accounts": {}, "account_groups": {"codex": ""}}),
                (self.f, "t3_ports", lambda: None)):
            p = mock.patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        sb.write_json(path, {"ts": 1, "peers": {"oldname": {"ssh": True}, "oakbox": {"ssh": False, "account_groups": {"codex": "x"}},
                                                "elmbox": {"ssh": True}}})

    def link(self, **req):
        req = dict({"peers": {m: BOXES[m] for m in ("oakbox", "elmbox")}, "self": "birchbox", "only_t3": True}, **req)
        out = io.StringIO()
        with mock.patch.object(self.f.sys, "stdin", io.StringIO(json.dumps(req))), contextlib.redirect_stdout(out):
            self.f.cmd_fed_user(types.SimpleNamespace(action="link"))
        return json.loads(out.getvalue())

    def test_a_machine_that_was_renamed_isnt_asked(self):
        self.assertEqual(self.core.fed_peers(), {"elmbox": BOXES["elmbox"]})

    def test_the_owners_pass_says_who_answers_and_keeps_what_was_chosen(self):
        self.assertEqual(self.link(note=True)["away"], ["elmbox"])
        self.assertEqual(self.core.fed_peers(), {"oakbox": BOXES["oakbox"]})
        st = sb.read_json(self.f.FED_STATE)
        self.assertGreater(st["ts"], 1)
        self.assertEqual(st["peers"]["oakbox"]["account_groups"], {"codex": "x"})
        self.assertEqual(set(self.asked), {"box _portal status"})   # nothing is copied

    def test_a_machine_that_doesnt_answer_in_time_is_away_not_a_crash(self):
        """ssh to a machine on a dropping network hung past its 20 s timeout, and the whole pass ended with TimeoutExpired."""
        self.up, self.slow = {"oakbox", "elmbox"}, {"elmbox"}
        self.assertEqual(self.link(note=True)["away"], ["elmbox"])
        self.assertEqual(self.core.fed_peers(), {"oakbox": BOXES["oakbox"]})
        self.assertFalse(self.f.fed_link_peer("elmbox", BOXES["elmbox"], False, notes := [])["ssh"])
        self.assertEqual(notes, ["can't ssh to elmbox yet"])

    def test_a_relink_by_hand_leaves_the_list_alone(self):
        self.link()
        self.assertEqual(sb.read_json(self.f.FED_STATE)["ts"], 1)


if __name__ == "__main__":
    unittest.main()
