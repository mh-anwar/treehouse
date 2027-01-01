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
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401

sys.path.insert(0, sbtestenv.LIB)
import sbplace  # noqa: E402
import sbrouter  # noqa: E402
import sbroutermoves  # noqa: E402
import sbrouterusage  # noqa: E402

NOW = 1_800_000_000


def sub(sid, week_left, week_reset_h, agents=0, plan_units=1.0, short_left=1.0, short_reset_h=4.0,
        driver="claudeAgent", pref="normal", burn=0.0, read_age=60, billing="subscription"):
    wins = [{"kind": "week", "left": week_left, "resets_at": NOW + int(week_reset_h * 3600), "read_at": NOW - read_age}]
    if short_left is not None:
        wins.append({"kind": "5h", "left": short_left, "resets_at": NOW + int(short_reset_h * 3600), "read_at": NOW - read_age})
    return {"id": sid, "label": sid, "driver": driver, "billing": billing, "plan_units": plan_units, "agents": agents,
            "burn": burn, "preference": pref, "windows": wins}


class OwnModelsOnly(unittest.TestCase):
    """The Antigravity plan resells Claude and GPT models; the router never uses it for them."""

    def test_choose(self):
        g1, g2 = sub("google-1", 0.9, 98, driver="antigravity"), sub("google-2", 0.9, 98, driver="antigravity")
        claude = sub("claude-1", 0.2, 98)
        for model in ("claude-opus-5-5", "claude-sonnet-5-5-high", "gpt-6.3-astra", "Claude-Opus-5-5"):
            self.assertIsNone(sbrouter.choose([g1, g2], NOW, model=model), model)
            self.assertEqual(sbrouter.choose([g1, claude, g2], NOW, model=model)["id"], "claude-1", model)
        for model in ("", "gemini-4-neon-high"):
            self.assertIn(sbrouter.choose([g1, g2], NOW, model=model)["id"], ("google-1", "google-2"))

    def test_rescue_leaves_the_plan(self):
        subs = {s["id"]: s for s in (sub("google-1", 0.9, 98, driver="antigravity"), sub("google-2", 0.9, 98, driver="antigravity"),
                                     sub("claude-1", 0.5, 98))}
        for model in ("claude-opus-5-5", "claude-opus-5-5-high"):
            item = {"provider": "google-1", "model": model, "interaction_mode": "default"}
            self.assertEqual(sbroutermoves.choose_target(item, {"subs": subs}, NOW)[:2], ("claude-1", "claude-opus-5-5"))
        del subs["claude-1"]       # nobody else has it: a Google sign-in, with a Google model
        prov, model, *_ = sbroutermoves.choose_target(item, {"subs": subs}, NOW)
        self.assertEqual(prov, "google-2")
        self.assertTrue(model.startswith("gemini"), model)

    def test_the_table_never_offers_it(self):
        for fam, v in sbrouter.load_model_table()["models"].items():
            self.assertTrue(sbrouter.serves(v["provider"], v["default_model"]), fam)
        table = {"tiers": ["top"], "models": {"claude-x": {"provider": "antigravity", "tier": "top", "default_model": "claude-x-1"}}}
        self.assertEqual(sbrouter.default_model_for_driver("antigravity", table=table), "")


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
        # 15% left with 3 agents -> lasts 0.75h < 2h -> rejected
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

    def test_5h_window_protection_and_proxy_preference(self):
        # High weekly % but 10% 5h left -> demoted behind healthy 5h subscription
        low5h = sub("low-5h", 0.90, 24, short_left=0.10, short_reset_h=0.4)
        healthy = sub("healthy", 0.70, 72, short_left=0.80, short_reset_h=4.0)
        self.assertFalse(sbrouter.evaluate(low5h, NOW)["fits"])
        self.assertEqual(sbrouter.choose([low5h, healthy], NOW)["id"], "healthy")
        # Below 30% 5h tapers score smoothly so fresher 5h wins on otherwise equal plans
        tapering = sub("taper", 0.80, 48, short_left=0.20, short_reset_h=3.0)
        fresh = sub("fresh", 0.80, 48, short_left=0.90, short_reset_h=3.0)
        self.assertGreater(sbrouter.evaluate(fresh, NOW)["score"], sbrouter.evaluate(tapering, NOW)["score"])
        # Direct subscription slightly preferred over proxy when both are equal
        direct = sub("direct", 0.80, 48, billing="subscription")
        proxied = sub("proxied", 0.80, 48, billing="proxy")
        self.assertEqual(sbrouter.choose([direct, proxied], NOW)["id"], "direct")

    def test_billing_safety_never_picks_api_key_automatically(self):
        api = sub("api-paid", 1.0, 168, billing="api_key")
        low_sub = sub("flat-sub", 0.02, 10, short_left=0.05, billing="subscription")
        # Even when the only flat-rate subscription is critically low, api_key is never chosen
        pick = sbrouter.choose([api, low_sub], NOW)
        self.assertEqual(pick["id"], "flat-sub")
        # If ONLY api_key exists, returns None rather than spending API money
        self.assertIsNone(sbrouter.choose([api], NOW))
        self.assertEqual(sbrouter.evaluate(api, NOW)["state"], "paid_api")
        # Omitted billing fails closed (treated as unknown, rejected by default)
        omitted = dict(low_sub)
        omitted.pop("billing", None)
        self.assertEqual(sbrouter.evaluate(omitted, NOW)["state"], "unverified_billing")
        self.assertIsNone(sbrouter.choose([omitted], NOW))
        # Detect billing modes from real credential layouts & CLI env precedence
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", ".credentials.json"), "w") as f:
                json.dump({"claudeAiOauth": {"accessToken": "tok", "subscriptionType": "max"}}, f)
            c_out = os.path.join(home, ".claude-signedout")
            os.makedirs(c_out)
            with open(os.path.join(c_out, ".credentials.json"), "w") as f:
                json.dump({"mcpOAuth": {}}, f)
            c_console = os.path.join(home, ".claude-console")
            os.makedirs(c_console)
            with open(os.path.join(c_console, ".credentials.json"), "w") as f:
                json.dump({"claudeAiOauth": {"accessToken": "tok", "subscriptionType": "console"}}, f)
            os.makedirs(os.path.join(home, ".codex"))
            with open(os.path.join(home, ".codex", "auth.json"), "w") as f:
                json.dump({"tokens": {"id_token": "tok"}}, f)
            c_api = os.path.join(home, ".codex-api")
            os.makedirs(c_api)
            with open(os.path.join(c_api, "auth.json"), "w") as f:
                json.dump({"auth_mode": "api_key", "OPENAI_API_KEY": "sk-test"}, f)
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, proc_env={}), "subscription")
            # Signed-out mcpOAuth-only or Console credentials are NOT treated as flat-rate subscriptions
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, home_path=c_out, proc_env={}), "unknown")
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, home_path=c_console, proc_env={}), "unknown")
            # Process env API key overrides OAuth files (matches real Claude/Codex CLI precedence!)
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, proc_env={"ANTHROPIC_API_KEY": "sk"}), "api_key")
            self.assertEqual(sbrouterusage.detect_billing("codex", home, proc_env={"OPENAI_API_KEY": "sk"}), "api_key")
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, env_map={"CLAUDE_CODE_USE_BEDROCK": "1"}, proc_env={}), "api_key")
            # Loopback proxy without direct API key -> proxy; external gateway or proxy+API key -> api_key
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, env_map={"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080"}, proc_env={}), "proxy")
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, env_map={"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080", "ANTHROPIC_API_KEY": "sk"}, proc_env={}), "api_key")
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, env_map={"ANTHROPIC_BASE_URL": "https://openrouter.example/v1"}, proc_env={}), "api_key")
            # One machine's proxy for the whole group is the person's own as well
            with unittest.mock.patch.object(sbrouterusage.sb, "boxes", return_value={"oakbox": "100.64.0.2"}):
                for url, want in (("http://100.64.0.2:8080", "proxy"), ("http://oakbox.tn.ts.net:8080", "proxy"),
                                  ("http://100.64.0.9:8080", "api_key"), ("https://oakbox.example.com", "api_key")):
                    self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, proc_env={}, env_map={
                        "ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": "t"}), want, url)
            self.assertEqual(sbrouterusage.detect_billing("codex", home, proc_env={}), "subscription")
            self.assertEqual(sbrouterusage.detect_billing("codex", home, home_path=c_api, proc_env={}), "api_key")


class RefusalStateMachine(unittest.TestCase):
    def test_refusal_overrides_high_percentage(self):
        # Incident (b): 70.7% left, but 429 refusals -> skipped for refused model only
        g = sub("google-1", 0.707, 96, driver="antigravity")
        c = sub("claude-1", 0.50, 48)
        g = sbrouter.record_refusal(g, 429, NOW, retry_after=120, scope="model", model="gemini-4")
        self.assertEqual(sbrouter.choose([g, c], NOW, model="gemini-4")["id"], "claude-1")
        # Other model and unspecified model not blocked by a single model-scoped refusal
        self.assertEqual(sbrouter.evaluate(g, NOW, model="gemini-flash")["state"], "ok")
        self.assertEqual(sbrouter.evaluate(g, NOW, model="")["state"], "ok")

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
            "codex-1": sub("codex-1", 0.20, 12, agents=2, driver="codex"),
            "codex-2": sub("codex-2", 0.99, 72, agents=0, driver="codex"),
        }, "starts": {}}
        ready = {"claude-1": "claudeAgent", "claude-2": "claudeAgent", "codex-1": "codex", "codex-2": "codex"}
        th = {"model": {"instanceId": "claude-1", "model": "claude-opus-4"}}
        # Named Claude model -> only considers claudeAgent (claude-2, never codex!)
        picked, _ = sbplace.choose_subscription("delegate_task", {"target": {"model": "claude-opus-4"}}, th, rst, ready, NOW)
        self.assertEqual(picked, "claude-2")
        # Named Codex model called FROM a Claude thread -> resolves codex driver, never claudeAgent!
        picked_cx, _ = sbplace.choose_subscription("delegate_task", {"target": {"model": "gpt-5.4"}}, th, rst, ready, NOW)
        self.assertEqual(picked_cx, "codex-2")
        # Explicit instanceId -> untouched
        picked2, _ = sbplace.choose_subscription("delegate_task", {"target": {"providerInstanceId": "claude-1"}}, th, rst, ready, NOW)
        self.assertEqual(picked2, "")


class ThreadSuccessorProtocol(unittest.TestCase):
    def _make_db(self, home, failure, status="failed", queued=0, pending_req=0, delegates=0, marker=""):
        ud = os.path.join(home, ".t3", "userdata")
        os.makedirs(ud, exist_ok=True)
        con = sqlite3.connect(os.path.join(ud, "statev2.sqlite"))
        con.executescript("""
            BEGIN;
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
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT, thread_id TEXT, payload_json TEXT, search_text TEXT);
            CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT);
        """)
        t_iso = "2026-12-22T20:00:00Z"
        con.execute("INSERT INTO projection_projects VALUES (?,?)", ("p1", "/srv/proj"))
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
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?)",
                        ("m1", "th1", json.dumps({"text": marker}), marker))
        con.commit()
        con.close()

    def test_thread_limit_does_not_close_the_pool_here_or_on_a_peer(self):
        now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
        for billing, message, other in (("proxy", "Usage limit reached", "ok"),
                                        ("subscription", "Usage limit reached", "out"),
                                        ("subscription", "Opus account usage limit reached", "out"),
                                        ("subscription", "Claude Opus: weekly limit reached for all models", "out"),
                                        ("subscription", "You've hit your Opus usage limit", "ok"),
                                        ("subscription", "Sonnet 4.6 limit reached", "ok"),
                                        ("subscription", "All credentials for model claude-opus-4 are cooling down", "ok")):
            with self.subTest(billing=billing, message=message), tempfile.TemporaryDirectory() as home, \
                    unittest.mock.patch.dict(os.environ, T3CODE_HOME=os.path.join(home, ".t3")):
                self._make_db(home, {"class": "usage_limit", "message": message, "resetAt": now + 7200})
                sbrouterusage.save_state(home, {"subs": {"claude-1": sub("claude-1", 0.5, 48, billing=billing)}})
                self.assertTrue(sbroutermoves.tick(home, {}, now)["ok"])
                for plans in (sbrouterusage.read_state(home)["subs"], sbrouterusage.summary_for_peer(home, now=now)):
                    plan = plans["claude-1"]
                    self.assertEqual(sbrouter.refusal_state(plan, now, "claude-opus-4")[0], "out")
                    self.assertEqual(sbrouter.refusal_state(plan, now, "all")[0], other)
                    self.assertEqual(sbrouter.refusal_state(plan, now + 7200, "claude-opus-4")[0], "ok")

    def test_upgrade_narrows_only_the_matching_pool_limit_without_restarting_its_timer(self):
        now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
        with tempfile.TemporaryDirectory() as home, unittest.mock.patch.dict(os.environ, T3CODE_HOME=os.path.join(home, ".t3")):
            self._make_db(home, {"class": "usage_limit", "message": "Usage limit reached"})
            pool = sub("claude-1", 0.5, 48, billing="proxy")
            pool = sbrouter.record_refusal(pool, 429, now, model="claude-opus-4", reason="Usage limit reached", weekly=True)
            pool = sbrouter.record_refusal(pool, 402, now, model="claude-opus-4", reason="Plan ended")
            sbrouterusage.save_state(home, {"subs": {"claude-1": pool}, "seen_refusals": {"th1:r1": now}})
            self.assertTrue(sbroutermoves.tick(home, {}, now + 30)["ok"])
            rows = sbrouterusage.read_state(home)["subs"]["claude-1"]["refusal_state"]["out"]
            self.assertEqual([(r["scope"], r["until"]) for r in rows], [("model", now + 3600), ("account", now + 3600)])

    def test_short_or_expired_limits_never_move_threads_or_start_another_wait(self):
        failed = sbroutermoves._iso_ts("2026-12-22T20:00:00Z")
        reset = failed + 4 * 3600 + 18 * 60
        pool_error = {"class": "usage_limit", "code": "api_error_429", "resetAt": reset,
                      "message": "All credentials for model claude-opus-4 are cooling down"}
        for now, failure, waiting in ((reset - 600, pool_error, True), (reset, pool_error, False),
                                      (reset + 60, pool_error, False), (failed + 3601, dict(pool_error, resetAt=None), False),
                                      (failed + 300, {"class": "provider_error", "code": "api_error_429"}, True)):
            with self.subTest(now=now, failure=failure), tempfile.TemporaryDirectory() as home, \
                    unittest.mock.patch.dict(os.environ, T3CODE_HOME=os.path.join(home, ".t3")):
                self._make_db(home, failure)
                pool = sub("claude-1", 0.5, 48, billing="proxy")
                other = sub("claude-2", 0.9, 96)
                sbrouterusage.save_state(home, {"subs": {"claude-1": pool, "claude-2": other}})
                run = unittest.mock.Mock(return_value=(0, {"threadId": "unexpected"}, ""))
                result = sbroutermoves.tick(home, {"ROUTER_SUCCESSOR": "on"}, now, t3_exec=run)
                self.assertTrue(result["ok"])
                run.assert_not_called()
                self.assertEqual([r["action"] for r in result["results"]], ["wait_t3"] if waiting else [])
                for plans in (sbrouterusage.read_state(home)["subs"], sbrouterusage.summary_for_peer(home, now=now)):
                    self.assertEqual(sbrouter.refusal_state(plans["claude-1"], now, "claude-opus-4")[0], "ok")

    def test_dead_account_switches_and_idempotent(self):
        with tempfile.TemporaryDirectory() as home:
            old = os.environ.get("T3CODE_HOME")
            os.environ["T3CODE_HOME"] = os.path.join(home, ".t3")
            try:
                now = sbroutermoves._iso_ts("2026-12-22T20:05:00Z")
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

                # Active switch (default lean /pickup mode): starts a fresh thread with compact prompt, idempotent!
                res = sbroutermoves.move_thread(home, items[0], rst, now,
                                                t3_exec=lambda a, **k: calls.append(a) or (0, {"threadId": "th-new"}, ""),
                                                active=True)
                self.assertEqual(res["action"], "done")
                self.assertEqual(res["mode"], "pickup")
                self.assertEqual(res["target_provider"], "claude-2")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:4], ["thread", "start", "--provider", "claude-2"])
                prompt_sent = calls[0][-1]
                self.assertIn("Pick up and continue", prompt_sent)
                self.assertIn("/wt/a", prompt_sent)
                self.assertLess(len(prompt_sent), 700)
                res2 = sbroutermoves.move_thread(home, items[0], rst, now,
                                                 t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""), active=True)
                self.assertEqual(res2["action"], "already_handled")
                self.assertEqual(len(calls), 1)
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_same_thread_mode_and_held_messages_never_send(self):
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
                                                check_fn=fake_check, active=True, mode="same_thread")
                self.assertEqual(res["action"], "switched_only_held")
                self.assertEqual(len(calls), 1)  # configure only, NEVER send!
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_timeout_recovery_checks_marker_globally_never_resends(self):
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
                # First try: `t3 thread start` times out (-1) even though T3 actually created the pickup thread
                r1 = sbroutermoves.move_thread(home, items[0], rst, now,
                                               t3_exec=lambda a, **k: (-1, {"timeout": True}, "TimeoutExpired"),
                                               active=True, mode="pickup")
                self.assertEqual(r1["action"], "uncertain_timeout")
                # Marker now appears in the NEW pickup thread in T3 v2 messages table
                con = sqlite3.connect(os.path.join(home, ".t3", "userdata", "statev2.sqlite"))
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?)",
                            ("m99", "th-pickup-99", json.dumps({"text": f"$pickup {sbroutermoves.marker_for('th1:r1')}"}),
                             f"$pickup continue {sbroutermoves.marker_for('th1:r1')}"))
                con.commit()
                con.close()
                # Next pass detects marker globally and finishes as done with ZERO t3 calls, recording new_thread_id!
                calls = []
                r2 = sbroutermoves.move_thread(home, items[0], rst, now + 60,
                                               t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""),
                                               active=True, mode="pickup")
                self.assertEqual(r2["action"], "done")
                self.assertTrue(r2.get("recovered"))
                self.assertEqual(r2.get("new_thread_id"), "th-pickup-99")
                self.assertEqual(calls, [])
            finally:
                if old is None:
                    os.environ.pop("T3CODE_HOME", None)
                else:
                    os.environ["T3CODE_HOME"] = old

    def test_pickup_chain_cap_and_api_key_excluded_from_failover(self):
        with tempfile.TemporaryDirectory() as home:
            now = NOW
            # Chain th1 -> th2 -> th3 -> th4: after 3 moves, th4 hits MAX_MOVES_24H cap
            sbroutermoves.append_journal(home, {"ts": now - 300, "key": "th1:r1", "thread_id": "th1", "origin_thread_id": "th1", "new_thread_id": "th2", "state": "done"})
            sbroutermoves.append_journal(home, {"ts": now - 200, "key": "th2:r1", "thread_id": "th2", "origin_thread_id": "th1", "new_thread_id": "th3", "state": "done"})
            sbroutermoves.append_journal(home, {"ts": now - 100, "key": "th3:r1", "thread_id": "th3", "origin_thread_id": "th1", "new_thread_id": "th4", "state": "done"})
            item = {"thread_id": "th4", "title": "Chain", "project_id": "p1", "worktree": "", "interaction_mode": "default",
                    "runtime_mode": "default", "run_id": "r1", "ordinal": 1, "completed_at": now - 50,
                    "provider": "claude-1", "model": "claude-opus-4",
                    "classification": {"action": "dead_account", "status": 403, "reset_at": 0, "reason": "ended"}}
            rst = {"subs": {
                "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
            }, "starts": {}}
            res = sbroutermoves.move_thread(home, item, rst, now, active=True)
            self.assertEqual(res["action"], "cap_reached")
            # Failover NEVER chooses a pay-per-token API key or unknown billing instance
            rst_api = {"subs": {
                "claude-1": sub("claude-1", 0.10, 10, driver="claudeAgent"),
                "claude-api": sub("claude-api", 1.0, 168, driver="claudeAgent", billing="api_key"),
                "claude-unk": sub("claude-unk", 1.0, 168, driver="claudeAgent", billing="unknown"),
            }, "starts": {}}
            prov, _, _, _ = sbroutermoves.choose_target(item, rst_api, now)
            self.assertEqual(prov, "")
            # Unknown model slug does not blindly jump to another driver
            item_unk = dict(item, model="custom-unknown-model-v9")
            rst_cross = {"subs": {
                "claude-1": sub("claude-1", 0.10, 10, driver="claudeAgent"),
                "codex-1": sub("codex-1", 0.90, 96, driver="codex"),
            }, "starts": {}}
            prov2, _, _, _ = sbroutermoves.choose_target(item_unk, rst_cross, now)
            self.assertEqual(prov2, "")
            # Known model jumping cross-driver gets a concrete default_model slug (never a bare prefix!)
            prov3, mdl3, _, _ = sbroutermoves.choose_target(item, rst_cross, now)
            self.assertEqual(prov3, "codex-1")
            self.assertIn(".", mdl3)  # e.g. gpt-5.4 or gpt-6.2-sol, not bare "gpt-5"

    def test_failed_child_keeps_checkout_until_t3_clears_retry(self):
        with tempfile.TemporaryDirectory() as home, unittest.mock.patch.dict(
            os.environ, {"T3CODE_HOME": os.path.join(home, ".t3")}
        ):
            self._make_db(home, {}, delegates=1)
            con = sqlite3.connect(sbroutermoves.db_path(home))
            self.addCleanup(con.close)
            con.execute("UPDATE orchestration_v2_projection_runs SET status='failed', completed_at=requested_at")
            for armed in (True, False):
                child = {"lineage": {"parentThreadId": "th1"}, "worktreePath": "/wt/a",
                         "limitRecovery": {"autoResume": armed, "resetAt": "2030-01-01T00:00:00Z"}}
                con.execute("UPDATE orchestration_v2_projection_threads SET payload_json=? WHERE thread_id='child1'",
                            (json.dumps(child),))
                con.commit()
                for checkout in ("/wt/a", "/wt/b", ""):
                    checks = sbroutermoves.thread_live_checks(home, "th1", "r1", checkout, "p1", now=NOW)
                    self.assertEqual(checks["live_delegates"], int(armed and checkout != "/wt/b"))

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

    def test_pickup_skips_plan_or_approval_mode_and_peer_summary_sanitizes(self):
        with tempfile.TemporaryDirectory() as home:
            item = {"thread_id": "th-plan", "title": "Plan", "project_id": "p1", "project_root": "/srv/p1",
                    "worktree": "", "interaction_mode": "plan", "runtime_mode": "default", "run_id": "r1",
                    "ordinal": 1, "completed_at": NOW - 300, "provider": "claude-1", "model": "claude-opus-4",
                    "classification": {"action": "dead_account", "status": 403, "reset_at": 0, "reason": "ended"}}
            rst = {"subs": {
                "claude-1": sub("claude-1", 0.50, 48, driver="claudeAgent"),
                "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
            }, "starts": {}}
            chk_ok = lambda *a, **k: {"ok": True, "same_run": True, "pending_requests": 0,
                                      "queued_or_active": 0, "live_delegates": 0, "marker_found": False}
            res = sbroutermoves.move_thread(home, item, rst, NOW, check_fn=chk_ok, active=True, mode="pickup")
            self.assertEqual(res["action"], "skipped_mode_guard")
            # summary_for_peer returns {} when ROUTER is off, and strips raw provider error text when on
            s_with_ref = sbrouter.record_refusal(sub("claude-1", 0.5, 48), 403, NOW, reason="secret provider error text")
            sbrouterusage.save_state(home, {"v": 1, "subs": {"claude-1": s_with_ref}, "prefs": {}, "starts": {}})
            self.assertEqual(sbrouterusage.summary_for_peer(home, cfg={"ROUTER": "0"}, now=NOW), {})
            on_sum = sbrouterusage.summary_for_peer(home, cfg={"ROUTER": "1"}, now=NOW)
            self.assertIn("claude-1", on_sum)
            self.assertNotIn("secret provider error text", json.dumps(on_sum))

    def test_5h_fallback_prefers_unknown_over_low_5h_and_respects_reserve(self):
        # Full 1x plan with 1 active agent lasts 1.25h on 5h -> cleanly fits under SHORT_HORIZON_H=1.0
        full1x = sub("full-1x", 1.0, 168, agents=1, short_left=1.0, short_reset_h=4.0)
        self.assertTrue(sbrouter.evaluate(full1x, NOW)["fits"])
        # Low-5h Codex (10% left) must NOT beat an idle unknown Claude account in fallback!
        low_codex = sub("codex", 0.80, 72, short_left=0.10, short_reset_h=2.0, driver="codex")
        idle_claude = {"id": "claude", "label": "claude", "driver": "claudeAgent", "billing": "subscription",
                       "plan_units": 1.0, "agents": 0, "burn": 0.0, "preference": "normal", "windows": []}
        self.assertEqual(sbrouter.choose([low_codex, idle_claude], NOW)["id"], "claude")
        # Non-reserve beats reserve in fallback
        res_sub = sub("res", 0.04, 10, short_left=0.5, pref="reserve")
        norm_sub = sub("norm", 0.03, 10, short_left=0.5, pref="normal")
        self.assertEqual(sbrouter.choose([res_sub, norm_sub], NOW)["id"], "norm")

    def test_limit_recovery_guard_and_unconfirmed_timeout_stops_retrying(self):
        with tempfile.TemporaryDirectory() as home:
            item = {"thread_id": "th-lr", "title": "LR", "project_id": "p1", "project_root": "/srv/p1",
                    "worktree": "", "interaction_mode": "default", "runtime_mode": "full-access", "run_id": "r1",
                    "ordinal": 1, "completed_at": NOW - 300, "provider": "claude-1", "model": "claude-opus-4",
                    "classification": {"action": "long_limit", "status": 429, "reset_at": NOW + 3600, "reason": "limit"}}
            rst = {"subs": {
                "claude-1": sub("claude-1", 0.10, 10, driver="claudeAgent"),
                "claude-2": sub("claude-2", 0.80, 72, driver="claudeAgent"),
            }, "starts": {}}
            # T3 limitRecovery armed -> wait_t3_limit_recovery (never spawns duplicate agent!)
            chk_lr = lambda *a, **k: {"ok": True, "same_run": True, "pending_requests": 0, "queued_or_active": 0,
                                      "live_delegates": 0, "limit_recovery_armed": True, "marker_found": False}
            for mode in ("pickup", "same_thread"):
                r_lr = sbroutermoves.move_thread(home, item, rst, NOW, check_fn=chk_lr, active=True, mode=mode,
                                                 t3_exec=lambda *a, **kw: self.fail("T3 already owns the retry"))
                self.assertEqual(r_lr["action"], "wait_t3_limit_recovery")
            with tempfile.TemporaryDirectory() as race_home:
                check = unittest.mock.Mock(side_effect=[{"ok": True, "same_run": True}, chk_lr()])
                cli = unittest.mock.Mock(return_value=(0, {}, ""))
                res = sbroutermoves.move_thread(race_home, item, rst, NOW, check_fn=check, active=True,
                                                mode="same_thread", t3_exec=cli)
                self.assertFalse(res["sent"])
                cli.assert_called_once()
                self.assertEqual(cli.call_args.args[0][:2], ["thread", "configure"])
            # Timeout with NO marker appearing on next tick -> marks uncertain_manual and stops retrying!
            chk_ok = lambda *a, **k: {"ok": True, "same_run": True, "pending_requests": 0, "queued_or_active": 0,
                                      "live_delegates": 0, "limit_recovery_armed": False, "marker_found": False}
            r1 = sbroutermoves.move_thread(home, item, rst, NOW,
                                           t3_exec=lambda a, **k: (-1, {"timeout": True}, "TimeoutExpired"),
                                           check_fn=chk_ok, active=True, mode="pickup")
            self.assertEqual(r1["action"], "uncertain_timeout")
            calls = []
            r2 = sbroutermoves.move_thread(home, item, rst, NOW + 60,
                                           t3_exec=lambda a, **k: calls.append(a) or (0, {}, ""),
                                           check_fn=chk_ok, active=True, mode="pickup")
            self.assertEqual(r2["action"], "uncertain_manual")
            self.assertEqual(calls, [])
            # Third tick sees journaled 'uncertain' and returns already_handled
            r3 = sbroutermoves.move_thread(home, item, rst, NOW + 120, check_fn=chk_ok, active=True, mode="pickup")
            self.assertEqual(r3["action"], "already_handled")

    def test_codex_apikey_spelling_and_claude_api_key_helper(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".codex"))
            with open(os.path.join(home, ".codex", "auth.json"), "w") as f:
                json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": "sk", "tokens": {"id_token": "old"}}, f)
            self.assertEqual(sbrouterusage.detect_billing("codex", home, proc_env={}), "api_key")
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", ".credentials.json"), "w") as f:
                json.dump({"claudeAiOauth": {"accessToken": "tok", "subscriptionType": "max"}}, f)
            with open(os.path.join(home, ".claude", "settings.json"), "w") as f:
                json.dump({"apiKeyHelper": "/usr/local/bin/get-key"}, f)
            self.assertEqual(sbrouterusage.detect_billing("claudeAgent", home, proc_env={}), "api_key")


if __name__ == "__main__":
    unittest.main()
