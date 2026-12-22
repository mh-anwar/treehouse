"""Unit tests for the usage-aware subscription router and thread successor (lib/sbrouter.py, lib/sbrouterusage.py,
lib/sbroutermoves.py). Covers all worked examples and hard cases from the design reviews, a 200-start simulation,
refusal scopes, and crash/race safety for same-thread switching. Stdlib only."""

import json
import os
import random
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401

sys.path.insert(0, sbtestenv.LIB)
import sbplace  # noqa: E402
import sbrouter  # noqa: E402
import sbrouterusage  # noqa: E402
import sbroutermoves  # noqa: E402

NOW = 1_800_000_000


def sub(sid, week_left, week_reset_h, agents=0, plan_units=1.0, short_left=1.0, short_reset_h=4.0,
        driver="claudeAgent", pref="normal", burn=0.0, read_age=60):
    wins = [{"kind": "week", "left": week_left, "resets_at": NOW + int(week_reset_h * 3600), "read_at": NOW - read_age}]
    if short_left is not None:
        wins.append({"kind": "5h", "left": short_left, "resets_at": NOW + int(short_reset_h * 3600), "read_at": NOW - read_age})
    return {"id": sid, "label": sid, "driver": driver, "plan_units": plan_units, "agents": agents,
            "burn": burn, "preference": pref, "windows": wins}


class RouterFormula(unittest.TestCase):
    def test_fourth_agent_avoids_nearly_empty_subscription(self):
        # 3 active agents on A (12% week left, resets in 10h) -> lasts 0.6h with a 4th -> skipped; B (84%, 98h, idle) wins
        a = sub("claude-1", 0.12, 10, agents=3)
        b = sub("chatgpt-1", 0.84, 98, agents=0, driver="codex")
        pick = sbrouter.choose([a, b], NOW)
        self.assertEqual(pick["id"], "chatgpt-1")
        self.assertTrue(pick["fits"])
        self.assertFalse(pick["all_low"])
        self.assertIn("36 min", pick["why"])

    def test_fourth_agent_at_15_percent_still_rejected(self):
        # F1 from review-of-router-sol: 15% left with 3 agents -> lasts 0.75h < 2h -> rejected
        a = sub("sub-a", 0.15, 10, agents=3)
        b = sub("sub-b", 0.84, 98, agents=0)
        pick = sbrouter.choose([a, b], NOW)
        self.assertEqual(pick["id"], "sub-b")

    def test_short_window_nearly_empty_needs_first_request_allowance(self):
        # Sol's hard case: 100% weekly, 0.1% short resetting in 1.2 min -> 0.001*0.125 = 0.000125 < FIRST_REQ_UNITS -> B wins
        a = sub("sub-a", 1.0, 48, short_left=0.001, short_reset_h=0.02)
        b = sub("sub-b", 0.8, 48, short_left=1.0, short_reset_h=4.0)
        pick = sbrouter.choose([a, b], NOW)
        self.assertEqual(pick["id"], "sub-b")

    def test_reset_floor_prevents_36s_blowup(self):
        # With 1h reset floor, a 36s reset doesn't score 140x; score is bounded by lasts/1h
        small = sub("small", 0.07, 0.01, short_left=1.0)
        ev = sbrouter.evaluate(small, NOW)
        self.assertLess(ev["score"], 2.0)

    def test_expiring_allowance_used_before_big_idle_plan_then_spreads(self):
        x = sub("expiring", 0.30, 2.0, short_left=1.0, short_reset_h=2.0)
        y = sub("big", 0.80, 100.0, plan_units=5.0, short_left=1.0, short_reset_h=4.0)
        starts = {"expiring": [], "big": []}
        picks = []
        for i in range(4):
            p = sbrouter.choose([x, y], NOW + i, starts_by_sub=starts)
            picks.append(p["id"])
            starts[p["id"]].append({"ts": NOW + i, "n": 1})
        self.assertEqual(picks[0], "expiring")
        self.assertIn("big", picks[1:])

    def test_all_low_falls_back_to_longest_lasting_shortest_window(self):
        a = sub("a", 0.03, 10, short_left=0.5)
        b = sub("b", 0.05, 10, short_left=0.5)
        pick = sbrouter.choose([a, b], NOW)
        self.assertEqual(pick["id"], "b")
        self.assertTrue(pick["all_low"])
        self.assertFalse(pick["fits"])

    def test_preferences_never_reserve_prefer(self):
        a = sub("a", 0.50, 24, pref="never")
        b = sub("b", 0.50, 24, pref="reserve")
        c = sub("c", 0.40, 48, pref="normal")
        self.assertEqual(sbrouter.choose([a, b, c], NOW)["id"], "c")
        # When only reserve fits, reserve is chosen
        c_low = sub("c", 0.02, 48, pref="normal")
        self.assertEqual(sbrouter.choose([a, b, c_low], NOW)["id"], "b")

    def test_stale_and_unknown_readings(self):
        stale = sub("stale", 0.90, 48, read_age=7200)  # > 60 min -> unknown
        fresh = sub("fresh", 0.50, 48, read_age=60)
        self.assertEqual(sbrouter.choose([stale, fresh], NOW)["id"], "fresh")
        # Future clock jump -> treated as unknown
        future = sub("future", 0.90, 48, read_age=-300)
        self.assertEqual(sbrouter.evaluate(future, NOW)["state"], "unknown")
        # Unknown rate limited to 1 start per 10 min
        stale["last_unknown_start"] = NOW - 60
        fresh_low = sub("low", 0.04, 48, read_age=60)
        self.assertEqual(sbrouter.choose([stale, fresh_low], NOW)["id"], "low")


class RefusalStateMachine(unittest.TestCase):
    def test_refusal_overrides_high_percentage(self):
        # Incident (b): 70.7% left, but 429 refusals -> skipped
        g = sub("google-1", 0.707, 96, driver="antigravity")
        c = sub("claude-1", 0.50, 48)
        g = sbrouter.record_refusal(g, 429, NOW, retry_after=120, scope="model", model="gemini-4")
        self.assertEqual(sbrouter.choose([g, c], NOW, model="gemini-4")["id"], "claude-1")
        # Other model not refused under model-scoped refusal
        self.assertEqual(sbrouter.evaluate(g, NOW, model="gemini-flash")["state"], "ok")

    def test_escalating_429_backoff_and_success_clears(self):
        s = sub("s", 0.80, 48)
        for i in range(3):
            s = sbrouter.record_refusal(s, 429, NOW + i * 60, retry_after=60, scope="account")
        st, _, until = sbrouter.refusal_state(s, NOW + 120)
        self.assertEqual(st, "short")
        self.assertGreaterEqual(until, NOW + 120 + 900)
        s = sbrouter.record_success(s, NOW + 200)
        self.assertEqual(sbrouter.refusal_state(s, NOW + 201)[0], "ok")

    def test_402_and_403_plan_ended(self):
        s = sub("s", 0.50, 48)
        s_out = sbrouter.record_refusal(s, 402, NOW, reset_at=NOW + 7200, reason="balance exhausted")
        self.assertEqual(sbrouter.refusal_state(s_out, NOW + 10)[0], "out")
        s_dead = sbrouter.record_refusal(s, 403, NOW, reason="plan has ended or payment is past due")
        self.assertEqual(sbrouter.refusal_state(s_dead, NOW + 10)[0], "dead")
        # Plain success without good usage does not revive a dead account
        s_still = sbrouter.record_success(s_dead, NOW + 20, good_usage=False)
        self.assertEqual(sbrouter.refusal_state(s_still, NOW + 21)[0], "dead")
        # Good usage + success revives it
        s_ok = sbrouter.record_success(s_dead, NOW + 20, good_usage=True)
        self.assertEqual(sbrouter.refusal_state(s_ok, NOW + 21)[0], "ok")

    def test_529_transient_ignored_under_10m_then_pauses(self):
        s = sub("s", 0.80, 48)
        s = sbrouter.record_refusal(s, 529, NOW, reason="overloaded")
        self.assertEqual(sbrouter.refusal_state(s, NOW + 60)[0], "ok")
        s = sbrouter.record_refusal(s, 529, NOW + 650, reason="overloaded")
        self.assertEqual(sbrouter.refusal_state(s, NOW + 660)[0], "short")

    def test_200_start_simulation_spreads_without_piling(self):
        rng = random.Random(42)
        subs = [
            sub("big", 0.80, 72, plan_units=5.0, short_left=1.0),
            sub("mid", 0.85, 96, plan_units=1.0, short_left=1.0),
            sub("small", 0.60, 36, plan_units=1.0, short_left=1.0),
        ]
        starts = {s["id"]: [] for s in subs}
        counts = {s["id"]: 0 for s in subs}
        t = NOW
        for _ in range(200):
            t += rng.randint(5, 60)
            # Refresh reading timestamps to stay fresh
            for s in subs:
                for w in s["windows"]:
                    w["read_at"] = t - 30
                    w["resets_at"] = max(w["resets_at"], t + 7200)
            p = sbrouter.choose(subs, t, starts_by_sub=starts)
            self.assertIsNotNone(p)
            counts[p["id"]] += 1
            starts[p["id"]].append({"ts": t, "n": 1})
        # Every subscription gets used, and the 5x plan takes the largest share
        self.assertTrue(all(v > 0 for v in counts.values()), counts)
        self.assertGreater(counts["big"], counts["small"], counts)


class ReadyLoginsAndHook(unittest.TestCase):
    def test_second_claude_profile_checked_in_its_own_folder_and_antigravity_detected(self):
        with tempfile.TemporaryDirectory() as home:
            ud = os.path.join(home, ".t3", "userdata")
            os.makedirs(ud)
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", ".credentials.json"), "w") as f:
                f.write("{}")
            c2 = os.path.join(home, ".claude-2")
            os.makedirs(c2)
            # c2 has NO credentials yet -> must NOT show as ready even though default ~/.claude is signed in!
            agy_dir = os.path.join(home, ".gemini", "antigravity-cli")
            os.makedirs(agy_dir)
            with open(os.path.join(agy_dir, "antigravity-oauth-token"), "w") as f:
                f.write('{"token":{}}')
            with open(os.path.join(ud, "settings.json"), "w") as f:
                json.dump({"providerInstances": {
                    "claude-2": {"driver": "claudeAgent", "homePath": c2},
                    "antigravity": {"driver": "antigravity", "enabled": True},
                }}, f)
            ready = sbplace.ready_logins(home, env={})
            self.assertIn("claudeAgent", ready)
            self.assertNotIn("claude-2", ready)
            self.assertEqual(ready.get("antigravity"), "antigravity")
            # Now sign in claude-2 -> becomes ready
            with open(os.path.join(c2, ".credentials.json"), "w") as f:
                f.write('{"token":"x"}')
            ready2 = sbplace.ready_logins(home, env={})
            self.assertEqual(ready2.get("claude-2"), "claudeAgent")

    def test_choose_subscription_respects_named_model_and_explicit_instance(self):
        rst = {"subs": {
            "claude-1": sub("claude-1", 0.10, 10, agents=3, driver="claudeAgent"),
            "claude-2": sub("claude-2", 0.90, 96, agents=0, driver="claudeAgent"),
            "codex": sub("codex", 0.99, 12, agents=0, driver="codex"),
        }, "starts": {}}
        ready = {"claude-1": "claudeAgent", "claude-2": "claudeAgent", "codex": "codex"}
        th = {"model": {"instanceId": "claude-1", "model": "claude-opus-4"}}
        # Named model -> only considers same driver (claude-2, never codex!)
        picked, _ = sbplace.choose_subscription("delegate_task", {"target": {"model": "claude-opus-4"}}, th, rst, ready, NOW)
        self.assertEqual(picked, "claude-2")
        # Explicit instanceId -> untouched
        picked2, _ = sbplace.choose_subscription("delegate_task", {"target": {"providerInstanceId": "claude-1"}}, th, rst, ready, NOW)
        self.assertEqual(picked2, "")


class ThreadSuccessorProtocol(unittest.TestCase):
    def _make_db(self, home, failure, status="failed", queued=0, pending_req=0, delegates=0, marker=""):
        ud = os.path.join(home, ".t3", "userdata")
        os.makedirs(ud, exist_ok=True)
        con = sqlite3.connect(os.path.join(ud, "statev2.sqlite"))
        con.executescript("""
            CREATE TABLE effect_sql_migrations (migration_id INTEGER, created_at TEXT, name TEXT);
            INSERT INTO effect_sql_migrations VALUES (164, '2026-12-22', 'v164');
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT, project_id TEXT, title TEXT, interaction_mode TEXT, runtime_mode TEXT,
                archived_at TEXT, deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT, requested_at TEXT,
                completed_at TEXT, provider_instance_id TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_turn_items (
                thread_id TEXT, run_id TEXT, ordinal INTEGER, type TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
                runtime_request_id TEXT, thread_id TEXT, status TEXT, resolved_at TEXT);
            CREATE TABLE projection_thread_messages (thread_id TEXT, text TEXT);
        """)
        t_iso = "2026-12-22T20:00:00Z"
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?)",
                    ("th1", "p1", "Fix auth", "default", "full-access", None, None,
                     json.dumps({"worktreePath": "/wt/a", "modelSelection": {"model": "claude-opus-4"}})))
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?)",
                    ("r1", "th1", 1, status, t_iso, t_iso, "claude-1",
                     json.dumps({"providerInstanceId": "claude-1", "modelSelection": {"model": "claude-opus-4"}})))
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?)",
                    ("th1", "r1", 1, "error", json.dumps({"failure": failure})))
        if queued:
            con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?)",
                        ("r2", "th1", 2, "held", t_iso, None, "claude-1", "{}"))
        if pending_req:
            con.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?)",
                        ("req1", "th1", "open", None))
        if delegates:
            con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?)",
                        ("child1", "p1", "Child", "default", "full-access", None, None,
                         json.dumps({"worktreePath": "/wt/a", "parentThreadId": "th1"})))
            con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?)",
                        ("cr1", "child1", 1, "running", t_iso, None, "claude-2", "{}"))
        if marker:
            con.execute("INSERT INTO projection_thread_messages VALUES (?,?)", ("th1", marker))
        con.commit()
        con.close()

    def test_short_limit_left_to_t3_dead_account_switches_and_idempotent(self):
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("T3CODE_HOME")
            os.environ["T3CODE_HOME"] = os.path.join(home, ".t3")
            try:
                now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
                # Short limit (< 20 min) -> wait_t3
                c_short = sbroutermoves.classify_failure(
                    {"class": "usage_limit", "code": "api_error_429", "resetAt": "2026-12-22T20:15:00Z"}, now)
                self.assertEqual(c_short["action"], "wait_t3")

                # Dead account (403 plan ended)
                self._make_db(home, {"class": "provider_error", "code": "api_error_403",
                                     "message": "Your plan has ended or payment is past due"})
                ok, items, err = sbroutermoves.scan_failed_threads(home, now)
                self.assertTrue(ok, err)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["classification"]["action"], "dead_account")

                rst = {"subs": {
                    "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                    "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
                }, "starts": {}}

                # Report-only (default): never calls t3
                calls = []
                rep = sbroutermoves.move_thread(home, items[0], rst, now, t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=False)
                self.assertEqual(rep["action"], "reported")
                self.assertEqual(calls, [])

                # Active switch: configures claude-2 and sends once; second call is idempotent (already_handled)
                res = sbroutermoves.move_thread(home, items[0], rst, now, t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=True)
                self.assertEqual(res["action"], "done")
                self.assertEqual(res["target_provider"], "claude-2")
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0][:3], ["thread", "configure", "th1"])
                self.assertEqual(calls[1][:3], ["thread", "send", "th1"])
                res2 = sbroutermoves.move_thread(home, items[0], rst, now, t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=True)
                self.assertEqual(res2["action"], "already_handled")
                self.assertEqual(len(calls), 2)
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_held_messages_switch_only_and_never_send(self):
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("T3CODE_HOME")
            os.environ["T3CODE_HOME"] = os.path.join(home, ".t3")
            try:
                now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
                self._make_db(home, {"class": "provider_error", "code": "api_error_403", "message": "plan has ended"},
                              queued=0)
                ok, items, _ = sbroutermoves.scan_failed_threads(home, now)
                rst = {"subs": {
                    "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                    "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
                }, "starts": {}}
                # Simulate a held message appearing between check 1 and check 2 (after configure!)
                calls, seq = [], [0]

                def fake_check(*a, **kw):
                    seq[0] += 1
                    return {"ok": True, "same_run": True, "pending_requests": 0,
                            "queued_or_active": 1 if seq[0] == 2 else 0, "live_delegates": 0, "marker_found": False}

                res = sbroutermoves.move_thread(home, items[0], rst, now,
                                                t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""),
                                                check_fn=fake_check, active=True)
                self.assertEqual(res["action"], "switched_only_held")
                self.assertEqual(len(calls), 1)  # configure only, NEVER send!
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_timeout_recovery_checks_marker_never_resends(self):
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("T3CODE_HOME")
            os.environ["T3CODE_HOME"] = os.path.join(home, ".t3")
            try:
                now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
                self._make_db(home, {"class": "provider_error", "code": "api_error_403", "message": "plan has ended"})
                ok, items, _ = sbroutermoves.scan_failed_threads(home, now)
                rst = {"subs": {
                    "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                    "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
                }, "starts": {}}
                # First try: configure succeeds, send times out (-1) even though T3 actually accepted it
                def timeout_send(args, **kw):
                    return (-1, {"timeout": True}, "TimeoutExpired") if args[1] == "send" else (0, {}, "")
                r1 = sbroutermoves.move_thread(home, items[0], rst, now, t3_exec=timeout_send, active=True)
                self.assertEqual(r1["action"], "uncertain_timeout")
                # Marker now appears in T3 DB
                con = sqlite3.connect(os.path.join(home, ".t3", "userdata", "statev2.sqlite"))
                con.execute("INSERT INTO projection_thread_messages VALUES (?,?)",
                            ("th1", f"continue {sbroutermoves.marker_for('th1:r1')}"))
                con.commit()
                con.close()
                # Next pass detects marker and finishes as done with ZERO t3 calls!
                calls = []
                r2 = sbroutermoves.move_thread(home, items[0], rst, now + 60,
                                               t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=True)
                self.assertEqual(r2["action"], "done")
                self.assertTrue(r2.get("recovered"))
                self.assertEqual(calls, [])
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_live_delegates_in_same_worktree_pause_move(self):
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("T3CODE_HOME")
            os.environ["T3CODE_HOME"] = os.path.join(home, ".t3")
            try:
                now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
                self._make_db(home, {"class": "provider_error", "code": "api_error_403", "message": "plan has ended"},
                              delegates=1)
                _, items, _ = sbroutermoves.scan_failed_threads(home, now)
                rst = {"subs": {
                    "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                    "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
                }, "starts": {}}
                calls = []
                res = sbroutermoves.move_thread(home, items[0], rst, now,
                                                t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=True)
                self.assertEqual(res["action"], "wait_delegates")
                self.assertEqual(calls, [])
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_plan_mode_never_moves_to_incompatible_driver(self):
        rst = {"subs": {
            "claude-1": sub("claude-1", 0.10, 10, driver="claudeAgent"),
            "antigravity": sub("antigravity", 0.95, 96, driver="antigravity"),
        }, "starts": {}}
        item = {"provider": "claude-1", "model": "claude-opus-4", "interaction_mode": "plan"}
        prov, _, _, _ = sbroutermoves.choose_target(item, rst, NOW)
        self.assertEqual(prov, "")


if __name__ == "__main__":
    unittest.main()
