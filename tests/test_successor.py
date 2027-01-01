"""Unit tests for the Machine Successor rule (lib/sbsuccessor.py, lib/sbfollow.py, lib/sharedbox-witness,
lib/sbadminsuccessor.py). Stdlib only."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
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
            lease = os.path.join(td, "lease")
            with mock.patch.object(sbsuccessor, "LEASE_RUN", lease), mock.patch.object(sbsuccessor.time, "clock_gettime", return_value=50):
                self.assertEqual(sbsuccessor.effective_role(cfg, td, "birchbox"), "secondary")
                for epoch, deadline, role in [(1, 60, "secondary"), (2, 50, "secondary"), (2, 60, "primary"),
                                              (2, "bad", "secondary"), (2, float("nan"), "secondary")]:
                    sb.write_json(lease, {"epoch": epoch, "until_mono": deadline, "main": "birchbox"})
                    self.assertEqual(sbsuccessor.effective_role(cfg, td, "birchbox"), role)
                    self.assertEqual(sbsuccessor.effective_role(cfg, td, "oakbox"), "secondary")
            # Old code (sbfed.role) only reads BOX_ROLE -> boots safely as secondary!
            self.assertEqual(sbfed.role(cfg), "secondary")

    def test_stale_runtime_cannot_restore_a_former_main(self):
        daemon = load_script("sharedbox-successor")
        node = sbsuccessor.NodeState("oakbox", "boot")
        self.assertEqual(sbsuccessor.wait_params(60)[0], sbsuccessor.PERMIT_S)
        grant = {"epoch": 1, "main": "oakbox"}
        self.assertFalse(node.on_witness_grant_or_renew(0, grant, 500))
        self.assertTrue(node.on_witness_grant_or_renew(500, grant, 501))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "runtime")
            daemon._save_runtime(node, path)
            node.sync_view({"epoch": 2, "main": "birchbox"}, 502)
            daemon._load_runtime(node, path)
            self.assertEqual(node.main, "birchbox")
            self.assertTrue(node.must_fence(503))


class RoleServices(unittest.TestCase):
    def setUp(self):
        # Other fixtures reload the program modules during discovery.
        self.enterContext(mock.patch.dict(sys.modules, sbcommon=sb, sbfed=sbfed, sbsuccessor=sbsuccessor))
        self.daemon = load_script("sharedbox-successor")
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.lease = os.path.join(self.root, "lease")
        self.enterContext(mock.patch.object(sbsuccessor, "LEASE_RUN", self.lease))
        self.enterContext(mock.patch.object(sb, "STATE_DIR", self.root))
        self.enterContext(mock.patch.object(self.daemon, "boottime", return_value=700))

    def test_site_and_bot_require_matching_authority_only_when_active(self):
        cfg = {"BOX_ROLE": "secondary", "SUCCESSOR_MODE": "off"}
        self.enterContext(mock.patch.object(sb, "load_config", return_value=cfg))
        self.enterContext(mock.patch.object(sbfed, "self_name", return_value="oakbox"))
        self.enterContext(mock.patch.object(sbsuccessor.time, "clock_gettime", return_value=700))

        def allowed(name):
            with mock.patch.object(sys, "argv", ["prog", "may-run", "--active-only", name]), self.assertRaises(SystemExit) as cm:
                self.daemon.main()
            return cm.exception.code == 0

        self.assertTrue(allowed("site"))
        cfg["SUCCESSOR_MODE"] = "watch"
        self.assertTrue(allowed("bot"))
        cfg["SUCCESSOR_MODE"] = "active"
        self.assertFalse(allowed("site"))
        os.mkdir(os.path.join(self.root, "successor"))
        sb.write_json(os.path.join(self.root, sbsuccessor.AUTHORITY_REL), {"main": "oakbox", "epoch": 2})
        for epoch, until, ok in [(1, 800, False), (2, 701, True), (2, 700, False)]:
            self.daemon.write_lease(epoch, until, "oakbox", path=self.lease)
            self.assertEqual(allowed("bot"), ok)
            self.assertEqual(allowed("site"), ok)

    def test_renewal_after_fence_resumes_once_and_failure_closes_gate(self):
        daemon = self.daemon
        node = sbsuccessor.NodeState("oakbox", "boot")
        node.sync_view({"epoch": 2, "main": "oakbox"}, 650)
        node.permit_until_mono = 900
        write = daemon.write_lease
        with mock.patch.object(daemon, "arm_fence_timer", side_effect=[True, True, False]), \
                mock.patch.object(daemon, "write_lease", side_effect=lambda *args: write(*args, path=self.lease)), \
                mock.patch.object(daemon, "_promote_movable_services") as promote, \
                mock.patch.object(daemon, "cmd_fence") as fence, mock.patch.object(daemon, "_watch_log"):
            self.assertTrue(daemon.publish_grant(node, {}, True))  # timer removed the last lease
            self.assertTrue(daemon.publish_grant(node, {}, True))
            promote.assert_called_once()
            self.assertFalse(daemon.publish_grant(node, {}, True))
            fence.assert_called_once()
            self.assertTrue(node.must_fence(700))

    def test_stale_timer_cannot_stop_renewed_role(self):
        daemon = self.daemon
        with mock.patch.object(sb, "load_config", return_value={"SUCCESSOR_MODE": "active"}), \
                mock.patch.object(sbfed, "role", side_effect=["primary", "secondary"]), \
                mock.patch.object(daemon, "stop_role_services") as stop:
            daemon.cmd_fence(mock.Mock(expired=True))
            stop.assert_not_called()
            daemon.cmd_fence(mock.Mock(expired=True))
            stop.assert_called_once()

    def test_fence_checks_user_services_too(self):
        daemon = self.daemon
        with mock.patch.object(daemon.glob, "glob", return_value=["/home/ada/.config/systemd/user"]), \
                mock.patch.object(sbfollow, "parse_follows_units", return_value={"demo": {"unit": "sb-demo.service"}}), \
                mock.patch.object(daemon, "clear_lease"), \
                mock.patch.object(daemon, "_bounded_users", side_effect=lambda _: daemon._user_follows_units()), \
                mock.patch.object(daemon.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "inactive")) as run:
            daemon.stop_role_services()
            cmds = [c.args[0] for c in run.call_args_list]
            self.assertEqual(len(cmds), 2 * (len(daemon.MOVABLE_SYSTEM_UNITS) + 1))
            self.assertEqual([c[3] for c in cmds if "--machine=ada@.host" in c], ["--no-block", "show"])
            self.assertNotIn("sb-t3.service", str(cmds))

    def test_system_jobs_go_first_and_failed_discovery_never_counts_as_a_fence(self):
        daemon = self.daemon
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[-1] == "list-followers":
                self.assertEqual(kw["timeout"], 10)
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            return subprocess.CompletedProcess(cmd, 0, "inactive")

        with mock.patch.object(daemon, "clear_lease"), mock.patch.object(daemon.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(SystemExit, "user services"):
                daemon.stop_role_services()
        self.assertEqual([c[-1] for c in calls], [*daemon.MOVABLE_SYSTEM_UNITS, "list-followers", *daemon.MOVABLE_SYSTEM_UNITS])
        self.assertTrue(all("stop" in c for c in calls[:2]))
        self.assertTrue(all("show" in c for c in calls[-2:]))

    def test_many_unresponsive_managers_cannot_multiply_stop_budget(self):
        daemon, now = self.daemon, [700.0]
        daemon.boottime.side_effect = lambda: now[0]

        def hung(cmd, **kwargs):
            now[0] += kwargs["timeout"]
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with mock.patch.object(daemon, "clear_lease"), mock.patch.object(daemon.subprocess, "run", side_effect=hung), \
                mock.patch.object(daemon, "_bounded_users", return_value=[("ada", "sb-x.service")] * 500):
            with self.assertRaisesRegex(SystemExit, "deadline"):
                daemon.stop_role_services()
        self.assertEqual(now[0], 700 + sbsuccessor.STOP_S)

    def test_special_files_do_not_block_role_enumeration(self):
        os.mkfifo(os.path.join(self.root, "sb-pipe.service"))
        with open(os.path.join(self.root, "sb-real.service"), "w") as f:
            f.write("# treehouse:follows-main=1\n")
        os.symlink("sb-real.service", os.path.join(self.root, "sb-link.service"))
        self.assertEqual(list(sbfollow.parse_follows_units(self.root)), ["real"])

    def test_independent_timer_keeps_existing_deadline_on_failure(self):
        daemon = self.daemon
        with mock.patch.object(daemon.subprocess, "run", side_effect=subprocess.TimeoutExpired("timer", 15)) as run:
            self.assertFalse(daemon.arm_fence_timer(600))
            run.assert_not_called()
            self.assertFalse(daemon.arm_fence_timer(800))
            run.assert_called_once()
            self.assertIn("--timer-property=WakeSystem=yes", run.call_args.args[0])


class WitnessProtocol(unittest.TestCase):
    def test_proof_of_previous_reply_and_boot_id_recovery(self):
        ws = sbsuccessor.WitnessState.bootstrap("birchbox", ["birchbox", "oakbox"], "boot-1", 100.0)
        tok1 = ws.record["reply_token"]
        # Wrong ack on same boot_id -> refused (one-way partition cannot renew!)
        ok, refused, why = ws.renew("birchbox", 1, "boot-1", "wrong-tok", 130.0)
        self.assertFalse(ok)
        self.assertIn("proof", why)
        self.assertEqual((ws.record["counter"], ws.record["last_seen"]), (1, 100.0))
        # Echoing the token of the refusal proves replies arrive -> succeeds and rotates it
        ok, rep, _ = ws.renew("birchbox", 1, "boot-1", refused["challenge"], 130.0)
        self.assertTrue(ok)
        self.assertNotEqual(rep["reply_token"], tok1)
        # A reboot needs a fresh challenge. Replaying an older boot cannot extend silence.
        ok, refused, _ = ws.renew("birchbox", 1, "boot-2", "", 160.0)
        self.assertFalse(ok)
        self.assertEqual(ws.record["last_seen"], 130.0)
        ok, rep2, _ = ws.renew("birchbox", 1, "boot-2", refused["challenge"], 161.0)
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

    def test_wait_policy_is_enforced_even_if_candidate_asks_for_less(self):
        ws = sbsuccessor.WitnessState.bootstrap("birchbox", ["oakbox"], "boot", 0, wait_s=900)
        self.assertFalse(ws.takeover("oakbox", 1, 1, "boot", 700, 700, wait_s=600)[0])
        self.assertFalse(ws.takeover("oakbox", 1, 1, "boot", float("nan"), 1000)[0])
        self.assertTrue(ws.takeover("oakbox", 1, 1, "boot", 900, 900)[0])

    def test_standalone_witness_http_handler(self):
        mod = load_script("sharedbox-witness")
        with tempfile.TemporaryDirectory() as td:
            k_birch = os.path.join(td, "birch")
            k_oak = os.path.join(td, "oak")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", k_birch], check=True)
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", k_oak], check=True)
            signers = os.path.join(td, "allowed_signers")
            with open(k_birch + ".pub") as fb, open(k_oak + ".pub") as fo, open(signers, "w") as f:
                f.write(sbfed.signer_line("birchbox", fb.read()) + "\n")
                f.write(sbfed.signer_line("oakbox", fo.read()) + "\n")
            state_path = os.path.join(td, "state.json")
            ws = mod.WitnessServer(state_path, signers, "", now=100.0)
            def wire(sender, path, payload, key, namespace):
                binding = {"id": os.urandom(32).hex(), "sender": sender, "path": path, "boot": payload["boot_id"]}
                return sbfed.wire(dict(payload, binding=binding), key, namespace=namespace)

            # Signed bootstrap
            w1 = wire("birchbox", "/bootstrap", {"main": "birchbox", "members": ["birchbox", "oakbox"], "boot_id": "b1"},
                            k_birch, namespace=mod.NAMESPACE)
            code, res = ws.handle("/bootstrap", json.dumps({"sender": "birchbox", **w1}), now=100.0)
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(res["doc"])["ok"])
            # Forged/unsigned request -> 403
            code_bad, _ = ws.handle("/renew", json.dumps({"sender": "birchbox", "doc": "{}", "sig": ""}), now=105.0)
            self.assertEqual(code_bad, 403)
            # Health
            code, hres = ws.handle("/health", b"", now=110.0)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(hres["doc"]), {"ok": True, "ready": True})     # public: no machine in it
            # Silence in watch mode grants nothing, even to a standby already armed.
            attempt = wire("oakbox", "/takeover", {"managed": True, "expected_epoch": 1, "expected_counter": 1,
                           "boot_id": "o1", "observed_wait_s": 600}, k_oak, namespace=mod.NAMESPACE)
            _, denied = ws.handle("/takeover", json.dumps({"sender": "oakbox", **attempt}), now=701)
            self.assertFalse(json.loads(denied["doc"])["ok"])
            renew = wire("birchbox", "/renew", {"managed": True, "epoch": 1, "boot_id": "b1",
                         "ack_token": json.loads(res["doc"])["reply_token"]}, k_birch, namespace=mod.NAMESPACE)
            _, grant = ws.handle("/renew", json.dumps({"sender": "birchbox", **renew}), now=702)
            self.assertTrue(json.loads(grant["doc"])["ok"])
            # Caller cannot bypass wait_s by sending wait_s=0.001
            w_fast = wire("oakbox", "/takeover", {"managed": True, "expected_epoch": 1, "expected_counter": 2, "boot_id": "o1",
                                 "observed_wait_s": 10, "wait_s": 0.001}, k_oak, namespace=mod.NAMESPACE)
            code, fres = ws.handle("/takeover", json.dumps({"sender": "oakbox", **w_fast}), now=722.0)
            self.assertEqual(code, 200)
            self.assertFalse(json.loads(fres["doc"])["ok"])
            # Takeover after 600s succeeds
            w2 = wire("oakbox", "/takeover", {"managed": True, "expected_epoch": 1, "expected_counter": 2, "boot_id": "o1", "observed_wait_s": 600},
                            k_oak, namespace=mod.NAMESPACE)
            code, tres = ws.handle("/takeover", json.dumps({"sender": "oakbox", **w2}), now=1302.0)
            self.assertEqual(code, 200)
            tbody = json.loads(tres["doc"])
            self.assertTrue(tbody["ok"])
            self.assertEqual(tbody["main"], "oakbox")
            self.assertEqual(tbody["epoch"], 2)
            # Reloading after a witness reboot (clock resets to 10.0) re-seeds last_seen cleanly (does not lock out!)
            ws2 = mod.WitnessServer(state_path, signers, "", now=10.0)
            self.assertEqual(ws2.ws.record["last_seen"], 10.0)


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

    def test_standby_uses_current_maintenance_and_power_holds(self):
        import sbadminsuccessor as admin
        import sbpower
        now = 100000
        cfg = dict(sb.DEFAULTS, BOXES="birchbox=100.64.0.1 oakbox=100.64.0.2", BOX_ROLE="primary")
        mark = {"at": now - 100, "until": now}
        docs = {"oakbox": {"ts": now, "maintenance": mark}}
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sb, "STATE_DIR", root), \
                mock.patch.object(admin, "fed_me", return_value="birchbox"), \
                mock.patch.object(admin, "fed_state", return_value={"docs": docs}), \
                mock.patch.object(admin.time, "time", return_value=now), \
                mock.patch.object(admin, "_load_conf", return_value={}):
            def reason():
                return admin.successor_status(cfg)["ineligible"].get("oakbox")
            self.assertIsNone(reason())
            mark["until"] += 300
            self.assertEqual(reason(), "in maintenance")
            docs["birchbox"] = {"maintenance_for": {"oakbox": {"cleared": now}}}
            self.assertIsNone(reason())
            docs.pop("birchbox")
            os.mkdir(os.path.join(root, "recovery"))
            os.mkdir(os.path.join(root, "fed"))
            sb.write_json(os.path.join(root, "recovery", "watch.json"), {"oakbox": {"maint_done": mark["at"]}})
            self.assertIsNone(reason())
            sb.write_json(os.path.join(root, sbpower.POWER_REL), {"holds": {"oakbox": {"at": now}}})
            self.assertEqual(reason(), "turned off on purpose")

    def test_standby_check_reports_a_missing_server_and_the_watch_limit(self):
        import sbadminsuccessor as admin
        cfg = dict(sb.DEFAULTS, BOXES="birchbox=100.64.0.1 oakbox=100.64.0.2")
        state = {"me": "birchbox", "mode": "watch", "watching": {}, "order": ["oakbox"],
                 "ineligible": {}, "role_locked": False, "witness": "https://example.net"}
        with mock.patch.object(admin, "successor_status", return_value=state), \
                mock.patch.object(admin.glob, "glob", return_value=["/home/ada/.config/systemd/user"]), \
                mock.patch.object(sbfollow, "parse_follows_units", return_value={"demo": {"exec": "/missing/demo"}}):
            result = admin.successor_test(cfg)
            self.assertFalse(result["ready"])
            self.assertIn("demo", str(result["issues"]))
            self.assertIn("no recent successful check", str(result["issues"]))
            self.assertFalse(admin.successor_action(dict(cfg, SUCCESSOR_MODE="watch"),
                                                    {"op": "take", "confirmed_off": True}, "ada")["ok"])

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

    def test_lease_non_movable_bypass_and_stale_sync_view(self):
        # Non-movable service (T3 with copies off) is allowed even with no lease!
        homes = sbsuccessor.default_homes("birchbox", copies_on=False)
        self.assertTrue(sbsuccessor.lease_valid(None, "t3", 100.0, homes=homes))
        self.assertFalse(sbsuccessor.lease_valid(None, "site", 100.0, homes=homes))
        # Stale witness view cannot overwrite main or reset obs_since_mono
        n = sbsuccessor.NodeState("oakbox", "b1", 0.0)
        n.sync_view({"epoch": 3, "main": "elmbox", "counter": 5, "members": ["birchbox", "oakbox", "elmbox"]}, 1000.0)
        self.assertEqual((n.epoch, n.main, n.obs_since_mono), (3, "elmbox", 1000.0))
        n.sync_view({"epoch": 2, "main": "birchbox", "counter": 1, "members": ["birchbox", "oakbox"]}, 1200.0)
        self.assertEqual((n.epoch, n.main, n.obs_since_mono), (3, "elmbox", 1000.0))
        n.sync_view({"epoch": 3, "main": "elmbox", "counter": 4, "members": ["birchbox", "oakbox", "elmbox"]}, 1250.0)
        self.assertEqual((n.epoch, n.main, n.obs_since_mono), (3, "elmbox", 1000.0))

    def test_witness_server_fails_closed_and_clamps_wait(self):
        mod = load_script("sharedbox-witness")
        with tempfile.TemporaryDirectory() as td:
            # Missing signers file -> fails closed with 403!
            srv = mod.WitnessServer(os.path.join(td, "state.json"), os.path.join(td, "missing"), "", now=1000.0)
            code, body = srv.handle("/bootstrap", json.dumps({"sender": "birchbox", "doc": "{}", "sig": "x"}).encode(), now=1000.0)
            self.assertEqual(code, 403)
            self.assertFalse(body["ok"])


if __name__ == "__main__":
    unittest.main()
