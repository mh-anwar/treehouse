"""Unit tests for the Machine Successor rule (lib/sbsuccessor.py, lib/sbfollow.py, lib/sharedbox-witness,
lib/sbadminsuccessor.py). Stdlib only."""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401

sys.path.insert(0, sbtestenv.LIB)
import sbcommon as sb  # noqa: E402
import sbfed  # noqa: E402
import sbfollow  # noqa: E402
import sbsuccessor  # noqa: E402


def load_script(name):
    path = os.path.join(sbtestenv.LIB, name)
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class TimingAndHomes(unittest.TestCase):
    def test_timing_inequality(self):
        self.assertTrue(sbsuccessor.timing_safe(420, 90, 600, 0.005))
        # Sol's 45s/15s still satisfies inequality, but 520+90 violates 600s wait
        self.assertFalse(sbsuccessor.timing_safe(520, 90, 600, 0.005))
        p, st, w = sbsuccessor.wait_params(10)
        self.assertEqual((p, st, w), (420.0, 90.0, 600.0))
        # Minimum wait is 10 min even if a smaller number is passed
        self.assertEqual(sbsuccessor.wait_params(3)[2], 600.0)

    def test_homes_copies_off_keeps_t3_non_movable(self):
        h = sbsuccessor.default_homes("birchbox", copies_on=False)
        self.assertFalse(h["t3"]["movable"])
        self.assertIn("site", sbsuccessor.movable_services(h))
        self.assertNotIn("t3", sbsuccessor.movable_services(h))
        # Non-movable local T3 is allowed to run even if main lease is absent/expired
        self.assertTrue(sbsuccessor.lease_valid({"epoch": 1, "until_mono": 100.0}, "t3", 50.0, homes=h))
        self.assertFalse(sbsuccessor.lease_valid({"epoch": 1, "until_mono": 100.0}, "site", 101.0, homes=h))

    def test_arming_fails_safe_with_old_versions(self):
        with tempfile.TemporaryDirectory() as td:
            # Armed: sharedbox.conf says BOX_ROLE=secondary, authority.json says birchbox is main
            cfg = {"SUCCESSOR_MODE": "active", "BOX_ROLE": "secondary"}
            os.makedirs(os.path.join(td, "successor"), exist_ok=True)
            sb.write_json_durable(os.path.join(td, sbsuccessor.AUTHORITY_REL),
                                  {"epoch": 2, "main": "birchbox", "members": ["birchbox", "oakbox"]}, mode=0o600)
            self.assertEqual(sbsuccessor.effective_role(cfg, td, "birchbox"), "primary")
            self.assertEqual(sbsuccessor.effective_role(cfg, td, "oakbox"), "secondary")
            # Old code (sbfed.role) only reads BOX_ROLE -> boots safely as secondary!
            self.assertEqual(sbfed.role(cfg), "secondary")


class WitnessProtocol(unittest.TestCase):
    def test_proof_of_previous_reply_and_boot_id_recovery(self):
        ws = sbsuccessor.WitnessState.bootstrap("birchbox", ["birchbox", "oakbox"], "boot-1", 100.0)
        tok1 = ws.record["reply_token"]
        # Wrong ack on same boot_id -> refused (one-way partition cannot renew!)
        ok, _, why = ws.renew("birchbox", 1, "boot-1", "wrong-tok", 130.0)
        self.assertFalse(ok)
        self.assertIn("proof", why)
        # Valid ack -> succeeds and rotates token
        ok, rep, _ = ws.renew("birchbox", 1, "boot-1", tok1, 130.0)
        self.assertTrue(ok)
        self.assertNotEqual(rep["reply_token"], tok1)
        # Clean reboot (new boot_id) -> succeeds without old RAM token (gives last main first chance!)
        ok, rep2, _ = ws.renew("birchbox", 1, "boot-2", "", 160.0)
        self.assertTrue(ok)
        self.assertEqual(rep2["counter"], 3)

    def test_takeover_cas_and_restart_notice_cap(self):
        ws = sbsuccessor.WitnessState.bootstrap("birchbox", ["birchbox", "oakbox", "elmbox"], "b1", 1000.0)
        # Restart announcement capped to 1 hour (3600s) even if caller asks for 10 hours
        ok, _ = ws.announce_restart("birchbox", 1, 36000.0, 1000.0)
        self.assertTrue(ok)
        self.assertEqual(ws.record["restart_until"], 4600.0)
        # Before restart_until + WAIT_S (5200): takeover refused
        ok, _, _ = ws.takeover("oakbox", 1, 1, "ob1", 600.0, 5000.0)
        self.assertFalse(ok)
        # At 5200: oakbox succeeds; simultaneous elmbox CAS fails!
        ok1, rep1, _ = ws.takeover("oakbox", 1, 1, "ob1", 600.0, 5200.0)
        ok2, _, why2 = ws.takeover("elmbox", 1, 1, "eb1", 600.0, 5200.0)
        self.assertTrue(ok1)
        self.assertEqual(rep1["epoch"], 2)
        self.assertEqual(rep1["main"], "oakbox")
        self.assertFalse(ok2)
        self.assertIn("CAS", why2)

    def test_standalone_witness_http_handler(self):
        mod = load_script("sharedbox-witness")
        with tempfile.TemporaryDirectory() as td:
            ws = mod.WitnessServer(os.path.join(td, "state.json"), "", "")
            # Bootstrap
            code, res = ws.handle("/bootstrap", json.dumps({
                "sender": "birchbox",
                "doc": json.dumps({"main": "birchbox", "members": ["birchbox", "oakbox"], "boot_id": "b1"}),
                "sig": "",
            }), now=100.0)
            self.assertEqual(code, 200)
            body = json.loads(res["doc"])
            self.assertTrue(body["ok"])
            # Health
            code, hres = ws.handle("/health", b"", now=110.0)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(hres["doc"])["main"], "birchbox")
            # Takeover after 600s
            code, tres = ws.handle("/takeover", json.dumps({
                "sender": "oakbox",
                "doc": json.dumps({"expected_epoch": 1, "expected_counter": 1, "boot_id": "o1", "observed_wait_s": 600}),
                "sig": "",
            }), now=710.0)
            self.assertEqual(code, 200)
            tbody = json.loads(tres["doc"])
            self.assertTrue(tbody["ok"])
            self.assertEqual(tbody["main"], "oakbox")
            self.assertEqual(tbody["epoch"], 2)


class DynamicRankingAndChainedRehoming(unittest.TestCase):
    def test_ranking_prefers_owner_choice_then_free_disk_and_skips_ineligible(self):
        now = 1_800_000_000
        ms = [
            {"name": "oakbox", "records_complete": True, "records_ts": now - 60, "disk_free_gb": 150},
            {"name": "elmbox", "records_complete": True, "records_ts": now - 60, "disk_free_gb": 200},
            {"name": "ashbox", "records_complete": True, "records_ts": now - 60, "disk_free_gb": 300, "excluded": True},
            {"name": "pinebox", "records_complete": True, "records_ts": now - 60, "disk_free_gb": 250, "role_locked": True},
        ]
        ranked, inelig = sbsuccessor.rank_candidates(ms, now, prefer="oakbox")
        self.assertEqual([m["name"] for m in ranked], ["oakbox", "elmbox"])
        self.assertIn("ashbox", inelig)
        self.assertIn("pinebox", inelig)
        # Without prefer, elmbox (200 GB) beats oakbox (150 GB)
        ranked2, _ = sbsuccessor.rank_candidates(ms, now)
        self.assertEqual([m["name"] for m in ranked2], ["elmbox", "oakbox"])

    def test_chained_a_to_b_to_c_rehoming_and_skip_bad_account(self):
        id1, id2 = "a" * 32, "b" * 32
        doc_a = {"box": "birchbox", "role": "secondary", "handover": {"to": "oakbox", "at": 100, "id": id1}}
        doc_b = {"box": "oakbox", "role": "secondary", "handover": {"to": "elmbox", "at": 200, "id": id2}}
        doc_c = {"box": "elmbox", "role": "primary", "handover": {"from": "oakbox", "at": 200, "id": id2},
                 "users": {"alice": {"uid": 2001, "status": "active", "home": "elmbox", "limits": {}, "keys": []}}}
        peers = {"birchbox": doc_a, "oakbox": doc_b, "elmbox": doc_c}
        # Direct check fails without peers, succeeds with peers along A -> B -> C!
        self.assertFalse(sbfed.handed_over("birchbox", doc_c, doc_a))
        self.assertTrue(sbfed.handed_over("birchbox", doc_c, doc_a, peers=peers))
        # plan_accounts rehomes alice from birchbox directly to elmbox
        acts = sbfed.plan_accounts(doc_c, {"alice": {"uid": 2001, "status": "active", "home_box": "birchbox", "limits": {}}},
                                   {"alice": 2001}, 2000, 2999, peers=peers)
        self.assertEqual(acts, [("rehome", "alice", "birchbox")])
        # One bad account quarantined when skip_bad=True while healthy account is taken
        users = {"alice": {"uid": 2001, "status": "active"}, "bad": {"uid": 2002, "status": "active"}}
        local = {"alice": {"uid": 2001, "home_box": "birchbox"}, "bad": {"uid": 2099, "home_box": "birchbox"}}
        recs, taken, skipped, probs = sbfed.merge_handover(
            users, local, {"alice": 2001, "bad": 2099}, 2000, 2999, "elmbox",
            peers=peers, frm_doc=doc_c, skip_bad=True)
        self.assertEqual(taken, ["alice"])
        self.assertIn("bad", skipped)
        self.assertEqual(len(probs), 1)

    def test_public_sites_ignores_superseded_dead_main_after_600s(self):
        docs = {"birchbox": {"public": "tun-1", "ts": 1000}}
        # Without superseded_before, still blocks at 1000 + 650 (under 900s)
        self.assertEqual(sbfed.public_sites(docs, 1650, me="oakbox", tunnel="tun-1"), ["birchbox"])
        # With superseded_before={"birchbox": 1050}, cleared once >= 600s past roster ts
        self.assertEqual(sbfed.public_sites(docs, 1650, me="oakbox", tunnel="tun-1",
                                            superseded_before={"birchbox": 1050}), [])

    def test_follows_main_readiness_check(self):
        svcs = {"proxy": {"exec": "/usr/local/bin/proxy --serve", "workdir": "/srv/proxy"}}
        rep = sbfollow.check_local_readiness(svcs, exists=lambda p: False, is_exec=lambda p: False)
        self.assertFalse(rep["proxy"]["ok"])
        issues = sbfollow.fleet_readiness_issues({"ashbox": rep})
        self.assertEqual(len(issues), 1)
        self.assertIn("ashbox", issues[0])

    def test_admin_successor_actions_and_manual_take(self):
        adm = sbtestenv.load_admin()
        cfg = dict(sb.DEFAULTS, BOXES="birchbox=100.64.0.1 oakbox=100.64.0.2", BOX_ROLE="secondary")
        with mock.patch.object(adm, "fed_me", return_value="oakbox"), \
                mock.patch.object(sb, "nix_settings", return_value={}):
            # Manual take without confirmation refused
            r0 = adm.successor_action(cfg, {"op": "take", "confirmed_off": False}, "alice")
            self.assertFalse(r0["ok"])
            # Manual take with confirmation succeeds and marks forced=True
            r1 = adm.successor_action(cfg, {"op": "take", "confirmed_off": True}, "alice")
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r1["forced"])


if __name__ == "__main__":
    unittest.main()
