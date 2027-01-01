"""Work that waits for a usage limit (lib/sbpause.py): what is used up, which restarts are called off and which never are,
delegates T3 holds back, and one resume for any number of reset notices. Made-up T3 databases. Stdlib only."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402

sys.path.insert(0, sbtestenv.LIB)
import sbpause  # noqa: E402
import sbplace  # noqa: E402
import sbroutermoves  # noqa: E402

NOW = 1_800_000_000
H = 3600
LIMIT = "Claude API rate limit reached. Try again later."


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(round(t % 1 * 1000)):03d}Z"


class FakeT3:
    """One account's T3 on one machine: its database, its settings, and a `t3` that settles and sends."""

    def __init__(self, home, account="", auto=False, proxy=""):
        self.home, self.calls, self.lock = home, [], threading.Lock()
        base = os.path.join(home, ".t3", "userdata")
        os.makedirs(base)
        inst = {"claudeAgent": {"driver": "claudeAgent", "displayName": "Claude"}}
        if proxy:
            inst["pool"] = {"driver": "claudeAgent", "displayName": "Pool",
                            "environment": [{"name": "ANTHROPIC_BASE_URL", "value": proxy}]}
        with open(os.path.join(base, "settings.json"), "w") as f:
            json.dump({"providerInstances": inst, "autoResumeLimitedThreads": auto}, f)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": {"accountUuid": account}} if account else {}, f)
        self.path = os.path.join(base, "statev2.sqlite")
        self.sql("""
            CREATE TABLE effect_sql_migrations (migration_id INTEGER);
            INSERT INTO effect_sql_migrations VALUES (185);
            CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, archived_at TEXT, deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
                requested_at TEXT, completed_at TEXT, provider_instance_id TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, run_id TEXT, ordinal INTEGER, type TEXT, status TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT, child_thread_id TEXT, origin TEXT,
                status TEXT, completed_at TEXT, updated_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id TEXT, status TEXT, resolved_at TEXT);
        """)
        self.thread("parent")

    def sql(self, text, *args):
        con = sqlite3.connect(self.path, timeout=10)
        con.execute("PRAGMA synchronous = OFF")
        try:
            con.execute(text, args) if args else con.executescript(text)
            con.commit()
        finally:
            con.close()

    def one(self, text, *args):
        con = sqlite3.connect(self.path)
        try:
            return con.execute(text, args).fetchone()
        finally:
            con.close()

    def thread(self, tid, archived=None, **payload):
        self.sql("INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?,?,NULL,?)", tid, archived, json.dumps(payload))

    def run(self, tid, status="failed", at=NOW - H, n=1, inst="claudeAgent", model="claude-opus-5-5", reset=0, message=LIMIT, **payload):
        rid, over = f"{tid}:r{n}", status in ("failed", "completed")
        self.sql("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?)", rid, tid, n, status, iso(at), iso(at) if over else None, inst,
                 json.dumps({"modelSelection": {"model": model}, "startedAt": iso(at) if over else None, **payload}))
        if status == "failed":
            self.sql("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,1,'error','failed',?)", tid, rid, json.dumps(
                {"failure": {"class": "usage_limit", "message": message, "resetAt": iso(reset) if reset else None}}))
        return rid

    def delegate(self, name, at=NOW - H, reset=NOW + 4 * H, armed=True, status="failed", prompt="", title="", by="limit-arm:x", **run):
        """A delegate of `parent` that stopped on a limit (or whatever `status` says)."""
        rec = {"runId": f"{name}:r1", "resetAt": iso(reset), "autoResume": armed, "requestId": by}
        self.thread(name, title=title or name, lineage={"parentThreadId": "parent", "relationshipToParent": "subagent"},
                    limitRecovery=rec if status == "failed" and armed is not None else None)
        self.run(name, status, at, reset=reset, **run)
        self.sql("INSERT INTO orchestration_v2_projection_subagents VALUES (?,'parent',?,'app_owned',?,?,?,?)", "task-" + name, name, status, iso(at),
                 iso(at), json.dumps({"prompt": prompt or name, "title": title or name, "startedAt": iso(at)}))

    def cancel_call(self, task, at, tool="mcp__t3-code__task_cancel", status="completed", answer=None):
        self.sql("INSERT INTO orchestration_v2_projection_turn_items VALUES ('parent','p1',1,'dynamic_tool',?,?)", status, json.dumps(
            {"toolName": tool, "input": {"taskId": task}, "startedAt": iso(at),
             "output": {"content": json.dumps(answer or {"taskId": task, "status": "failed"})}}))

    def edit(self, tid, **new):
        d = json.loads(self.one("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", tid)[0])
        d.update(new)
        self.sql("UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?", json.dumps(d), tid)
        return d

    def restart(self, tid, at, n=2, status="running", by="limit-arm:x", reset=0, **kw):
        """T3's own restart of run n-1: the new run says which one it goes on with and which request it answers."""
        self.run(tid, status, at, n=n, reset=reset, usageLimitContinuationOfRunId=f"{tid}:r{n - 1}", userMessageId=f"limit-resume:{tid}:r{n - 1}:1:{by}", **kw)
        if status == "failed":
            self.edit(tid, limitRecovery={"runId": f"{tid}:r{n}", "resetAt": iso(reset), "autoResume": True, "requestId": "limit-arm:y"})

    def t3(self, args, timeout=30):
        with self.lock:
            self.calls.append(args)
            tid = args[2]
            if args[1] == "settle":
                old = json.loads(self.one("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", tid)[0])
                rec = old.get("limitRecovery")
                self.edit(tid, settledOverride="settled", limitRecovery={**rec, "autoResume": False} if rec else None)
        return 0, {}, ""


class Base(unittest.TestCase):
    def setUp(self):
        old = os.environ.pop("T3CODE_HOME", None)
        if old is not None:
            self.addCleanup(os.environ.__setitem__, "T3CODE_HOME", old)
        p = unittest.mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
            os.environ.pop(k, None)

    def machine(self, **kw):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return FakeT3(d.name, **kw)


class LimitLookup(Base):
    def look(self, m):
        queries, real = [], sbroutermoves._open_ro

        def traced(path):
            con = real(path)
            con.set_trace_callback(queries.append)
            return con
        with unittest.mock.patch.object(sbroutermoves, "_open_ro", traced):
            look = sbpause.Look(m.home, NOW)
        return look, [q for q in queries if "projection_turn_items" in q]

    def test_no_recent_failure_skips_items_but_a_direct_check_can_see_an_old_limit(self):
        m = self.machine()
        old = m.run("parent", at=NOW - sbpause.LOOK_BACK - H)
        m.run("parent", "completed", n=2)
        look, queries = self.look(m)
        self.assertEqual(queries, [])
        self.assertEqual(look.newest["parent"]["status"], "completed")
        self.assertIn(old, sbpause.Look(m.home, NOW, "parent").limits)

    def test_searches_by_failed_run_even_in_a_thread_with_a_long_history(self):
        m = self.machine()
        m.sql("""INSERT INTO orchestration_v2_projection_turn_items
                 WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<10000)
                 SELECT 'parent','old-'||x,1,'error','failed','{}' FROM n;""")
        ids = {m.run("parent"), m.run("other'")}
        for columns in ("run_id, ordinal", "thread_id, run_id, ordinal"):
            with self.subTest(columns):
                m.sql(f"DROP INDEX IF EXISTS by_run; CREATE INDEX by_run ON orchestration_v2_projection_turn_items ({columns})")
                look, queries = self.look(m)
                self.assertEqual(set(look.limits), ids)
                self.assertEqual(len(queries), 1)
                plan = m.one("EXPLAIN QUERY PLAN " + queries[0])[3]
                self.assertIn("SEARCH", plan)
                self.assertIn("run_id=?", plan)

    def test_more_failed_runs_than_fit_in_one_query(self):
        m = self.machine()
        m.sql(f"""INSERT INTO orchestration_v2_projection_runs
                  WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<501)
                  SELECT 'r'||x,'parent',x,'failed','{iso(NOW)}','{iso(NOW)}','claudeAgent','{{}}' FROM n;
                  INSERT INTO orchestration_v2_projection_turn_items
                  SELECT thread_id,run_id,1,'error','failed','{{"failure":{{"class":"usage_limit"}}}}' FROM orchestration_v2_projection_runs;""")
        look, queries = self.look(m)
        self.assertEqual(len(look.limits), 501)
        self.assertEqual(len(queries), 2)

    def test_only_the_right_thread_and_root_count_without_an_index(self):
        m = self.machine()
        rid = m.run("parent", rootNodeId="root")
        m.sql("UPDATE orchestration_v2_projection_turn_items SET thread_id = 'elsewhere'")
        for payload in ("{oops", '{"nodeId":"child","failure":{"class":"usage_limit"}}', '{"failure":{"class":"other"}}'):
            m.sql("INSERT INTO orchestration_v2_projection_turn_items VALUES ('parent',?,2,'error','failed',?)", rid, payload)
        for thread in ("", "parent"):
            self.assertEqual(sbpause.Look(m.home, NOW, thread).limits, {})


class CallingOff(Base):
    def sweep(self, m, **kw):
        return sbpause.sweep(m.home, NOW, t3=m.t3, **kw)

    def test_a_cancelled_task_does_not_restart(self):
        m = self.machine()
        m.delegate("child")
        m.delegate("other")
        m.cancel_call("task-child", NOW - 60)
        self.assertEqual(self.sweep(m)["off"], ["child"])
        self.assertEqual(m.calls, [["thread", "settle", "child"]])
        self.sweep(m)
        self.assertEqual(len(m.calls), 1, "once is enough")

    def test_a_cancel_from_before_the_failure_does_not_count(self):
        m = self.machine()
        m.delegate("child")
        m.cancel_call("task-child", NOW - 2 * H)
        self.sweep(m)
        self.assertEqual(m.calls, [])

    def test_a_restart_that_hit_the_limit_again_stays_cancelled(self):
        m = self.machine()
        m.delegate("child", at=NOW - 6 * H, reset=NOW - 2 * H)
        m.cancel_call("task-child", NOW - 5 * H)
        m.restart("child", NOW - H, status="failed", reset=NOW + 3 * H)
        self.assertEqual(self.sweep(m)["off"], ["child"])

    def test_unsure_is_told_and_never_acted_on(self):
        for name, after in {
            "same task, still running": lambda m: m.delegate("second", at=NOW - 600, status="running", prompt="Fix the login"),
            "same title, other words": lambda m: m.delegate("second", at=NOW - 600, status="completed", prompt="Other", title="child"),
            "parent settled": lambda m: m.thread("parent", settledOverride="settled"),
            "parent archived": lambda m: m.thread("parent", archived=iso(NOW)),
            "same task, finished": lambda m: m.delegate("second", at=NOW - 600, status="completed", prompt="Fix the login"),
            "moved to a new thread": lambda m: sbroutermoves.append_journal(m.home, {"key": "child:child:r1", "state": "done", "new_thread_id": "n"}),
            "an earlier run handed over": lambda m: (sbpause.hand_over(m.home, "child", "child:r1", "x"), m.restart("child", NOW - 60, status="failed", reset=NOW + 4 * H)),
            "T3 lists it as cancelled": lambda m: m.sql("UPDATE orchestration_v2_projection_subagents SET status = 'cancelled'"),
        }.items():
            with self.subTest(name):
                m = self.machine()
                m.delegate("child", prompt="Fix the login")
                after(m)
                self.sweep(m)
                self.assertEqual(m.calls, [])
                row = sbpause.overview(m.home, NOW)["restarts"][0]
                self.assertTrue(row["taken_over"])
                self.assertFalse(row["sure"])
                self.assertEqual(row["plan"], NOW + 4 * H)

    def test_copies_started_together_are_each_wanted(self):
        m = self.machine()
        for n, at, st in (("a", NOW - H, "failed"), ("b", NOW - 2 * H, "completed"), ("c", NOW - 60, "completed")):
            m.delegate(n, at=at, status=st, prompt="Try it your own way")
        self.sweep(m)
        self.assertEqual(m.calls, [])

    def test_a_restart_somebody_asked_for_stays(self):
        m = self.machine()
        m.delegate("child", by="command:web:someone-pressed-it")
        m.cancel_call("task-child", NOW - 60)
        self.sweep(m)
        self.assertEqual(m.calls, [])
        self.assertTrue(sbpause.call_off(m.home, "child", NOW, t3=m.t3)["ok"], "asked for by name it does go")

    def test_a_hand_over(self):
        m = self.machine()
        m.delegate("child")
        sbpause.hand_over(m.home, "child", "child:r1", "another agent has the task")
        self.assertEqual(self.sweep(m)["off"], ["child"])

    def test_t3_setting_plans_it_before_it_is_noted(self):
        m = self.machine(auto=True)
        m.delegate("child", armed=None)
        self.assertEqual(sbpause.overview(m.home, NOW)["restarts"][0]["plan"], NOW + 4 * H)
        off = self.machine()
        off.delegate("child", armed=None)
        self.assertEqual(sbpause.overview(off.home, NOW)["restarts"], [])
        self.assertIn("A message in its thread goes on with it: child", sbpause.overview_text(sbpause.overview(off.home, NOW), NOW))

    def test_too_late_is_said(self):
        m = self.machine()
        m.delegate("child")
        m.cancel_call("task-child", NOW - 60)
        m.restart("child", NOW - 30)
        self.assertEqual(sbpause.call_off(m.home, "child", NOW, t3=m.t3)["state"], "started")
        self.assertEqual(m.calls, [])
        self.assertIn("Stop it: task_cancel task-child", sbpause.overview_text(sbpause.overview(m.home, NOW), NOW))

    def test_a_settle_that_did_nothing_is_not_called_done(self):
        m = self.machine()
        m.delegate("child")
        r = sbpause.call_off(m.home, "child", NOW, t3=lambda a, timeout=0: (1, {}, "no server"))
        self.assertEqual((r["ok"], r["state"]), (False, "failed"))
        self.assertEqual(sbpause.overview(m.home, NOW)["restarts"][0]["thread"], "child")

class WhatIsUsedUp(Base):
    def test_a_direct_sign_in_until_its_reset(self):
        m = self.machine()
        m.delegate("child")
        p = sbpause.paused(m.home, "claudeAgent", "claude-sonnet-5-5", NOW)
        self.assertEqual(p["until"], NOW + 4 * H)
        self.assertIn("Claude", p["why"])
        self.assertIsNone(sbpause.paused(m.home, "codex", "gpt-6.3-astra", NOW))
        self.assertIsNone(sbpause.paused(m.home, "", "", NOW))
        self.assertIsNone(sbpause.paused(m.home, "claudeAgent", "claude-sonnet-5-5", NOW + 4 * H + 1))
        self.assertEqual(os.stat(os.path.join(m.home, sbpause.STATE_REL)).st_mode & 0o777, 0o600)

    def test_a_pool_loses_only_the_model_that_was_refused(self):
        m = self.machine(proxy="http://100.64.0.7:8317")
        with unittest.mock.patch("sbrouterusage._is_own_url", return_value=True):
            m.delegate("child", inst="pool", model="pro/claude-opus-5-5")
            self.assertIsNotNone(sbpause.paused(m.home, "pool", "pro/claude-opus-5-5", NOW))
            self.assertIsNone(sbpause.paused(m.home, "pool", "all", NOW))

    def test_another_model_that_worked_narrows_it_and_the_same_one_ends_it(self):
        m = self.machine()
        m.delegate("child")
        m.thread("t2")
        m.run("t2", "completed", NOW - 600, model="claude-sonnet-5-5")
        self.assertIsNone(sbpause.paused(m.home, "claudeAgent", "claude-sonnet-5-5", NOW))
        self.assertIsNotNone(sbpause.paused(m.home, "claudeAgent", "claude-opus-5-5", NOW + 31))
        m.run("t2", "completed", NOW - 300, n=2)
        self.assertIsNone(sbpause.paused(m.home, "claudeAgent", "claude-opus-5-5", NOW + 90))

    def test_no_reset_time(self):
        m = self.machine()
        m.delegate("child", at=NOW - 60, reset=0, armed=None)
        self.assertEqual(sbpause.paused(m.home, "claudeAgent", "", NOW)["until"], NOW - 60 + H)
        self.assertIn("no time given", sbpause.overview_text(sbpause.overview(m.home, NOW), NOW))

    def test_a_fresh_reading_beats_the_time_in_the_message(self):
        m = self.machine()
        m.delegate("child", reset=NOW - 60, at=NOW - 5 * H)
        wins = [{"kind": "week", "left": 0.0, "resets_at": NOW + 40 * H, "read_at": NOW - 30}]
        with unittest.mock.patch("sbrouterusage.read_state", return_value={"subs": {"claudeAgent": {"windows": wins}}}):
            self.assertEqual(sbpause.paused(m.home, "claudeAgent", "", NOW)["until"], NOW + 40 * H)

    def test_never_an_error(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertIsNone(sbpause.paused(home, "claudeAgent", "", NOW))
            self.assertEqual((sbpause.status_line(home, NOW), sbpause.start_note(home, "x", "claudeAgent")), ("", ""))
            os.makedirs(os.path.join(home, ".t3", "userdata"))
            with open(os.path.join(home, ".t3", "userdata", "statev2.sqlite"), "w") as f:
                f.write("not a database at all, but long enough to be read as one" * 20)
            self.assertIsNone(sbpause.paused(home, "claudeAgent", "", NOW))
            self.assertEqual(sbpause.status_line(home, NOW), "")

    def test_other_machines_learn_nothing_private(self):
        m = self.machine(account="uuid-of-ada")
        m.delegate("child", title="Secret plan")
        text = json.dumps(sbpause.export(m.home, NOW))
        self.assertTrue(sbpause.export(m.home, NOW))
        for w in ("uuid-of-ada", "child", "Secret", LIMIT, "Claude", "claudeAgent"):
            self.assertNotIn(w, text)


class NotStarted(Base):
    def test_a_held_delegate_is_named_with_the_time_and_the_way_out(self):
        m = self.machine()
        m.delegate("child", armed=False)
        m.delegate("waits", at=NOW - 600, status="starting")
        m.delegate("fresh", at=NOW - 10, status="starting")
        d = sbpause.overview(m.home, NOW)
        self.assertEqual([w["thread"] for w in d["held"]], ["waits"])
        self.assertIn(sbpause.clock(NOW + 4 * H, NOW), sbpause.overview_text(d, NOW))
        self.assertIn("1 not started", sbpause.status_line(m.home, NOW))
        note = sbpause.start_note(m.home, "parent", "claudeAgent", "claude-opus-5-5", NOW)
        self.assertIn("another provider", note)
        self.assertEqual(sbpause.start_note(m.home, "parent", "codex", "", NOW), "")

    def test_a_sibling_start_neither_inherits_nor_clears_the_pool_wait(self):
        m = self.machine(proxy="http://127.0.0.1:8317")
        pinned = "pro/claude-opus-5-6"
        reset = NOW + 4 * H + 18 * 60
        m.delegate("limited", inst="pool", model=pinned, at=NOW - 900, reset=reset, armed=False)
        for name, model in (("retry", pinned), ("sibling", "all")):
            m.delegate(name, inst="pool", model=model, at=NOW - 600, status="starting")
        self.assertEqual(sbpause.start_note(m.home, "parent", "pool", "all", NOW), "")
        self.assertIn(pinned, sbpause.start_note(m.home, "parent", "pool", pinned, NOW))
        self.assertEqual([w["thread"] for w in sbpause.overview(m.home, NOW)["held"]], ["retry"])
        m.run("sibling", "completed", NOW - 300, n=2, inst="pool", model="all")
        self.assertEqual([w["thread"] for w in sbpause.overview(m.home, NOW)["held"]], ["retry"])
        self.assertFalse(sbpause.overview(m.home, reset)["held"])

    def test_a_delegate_that_started_since_proves_t3_holds_nothing(self):
        m = self.machine()
        m.delegate("child", armed=False)
        m.delegate("ran", at=NOW - 600, status="completed", model="claude-sonnet-5-5")
        self.assertEqual(sbpause.start_note(m.home, "parent", "claudeAgent", "claude-sonnet-5-5", NOW), "")

    def test_the_parent_hears_of_the_restart_when_it_starts_the_next_one(self):
        m = self.machine()
        m.delegate("child")
        self.assertIn("`box paused cancel child`", sbpause.start_note(m.home, "parent", "codex", "", NOW))
        self.assertEqual(sbpause.start_note(m.home, "somebody-else", "codex", "", NOW), "")


class SharedAllowance(Base):
    """Two machines on allowance A, one on B. A is used up, B is full, two reset notices come at once, one machine is offline."""

    def test_one_resume_and_no_start_where_there_is_no_room(self):
        birch, oak, elm = self.machine(account="A"), self.machine(account="A"), self.machine(account="B")
        full = {"elm": True}
        sbpause.refresh(birch.home, NOW - 2 * H)      # treehouse knew the account before the limit
        birch.delegate("work", armed=False)

        # What birch knows reaches oak the way placement reads it; elm has another account.
        for m in (oak, elm):
            path = os.path.join(m.home, sbplace.PEERS_REL)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"birchbox": {"paused": sbpause.export(birch.home, NOW)}, "asked": {"oakbox": NOW}}, f)

        def places(now, model="claude-opus-5-5", instance="claudeAgent"):
            """The machines a start may go to: its allowance has room, and so has the machine."""
            return [n for n, m in (("birch", birch), ("oak", oak), ("elm", elm))
                    if not sbpause.paused(m.home, instance, model, now) and not full.get(n)]
        self.assertEqual(places(NOW), [], "A is used up on both machines, B has no free place")
        self.assertEqual(places(NOW, "", ""), ["birch", "oak"], "a shell check needs no sign-in and goes on")
        full["elm"] = False
        self.assertEqual(places(NOW), ["elm"])

        # oak is offline: nothing is asked of it. Two reset notices reach birch in the same moment. Going on is T3's business, or
        # a message's: treehouse sends nothing, so it can't send anything twice.
        late, gate = NOW + 4 * H + 60, threading.Barrier(2)

        def notice():
            gate.wait()
            sbpause.sweep(birch.home, late, birch.t3)
        ts = [threading.Thread(target=notice) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual((birch.calls, oak.calls, elm.calls), ([], [], []))
        self.assertEqual(places(late), ["birch", "oak", "elm"], "after the reset everybody looks again")


class Far:
    """The other machine: its own T3, asked through the same command a real one gets."""

    def __init__(self, m=None):
        self.m, self.asked, self.during = m, [], None

    def name(self, env):
        return {"env-oak": "oakbox"}.get(env, "")

    def ask(self, name, op, *args, timeout=20):
        self.asked.append((op, *args))
        if not self.m:
            return None
        if op == "list":
            d = json.loads(json.dumps(sbpause.overview(self.m.home, NOW)))
            return None if d.get("unavailable") else d
        if self.during:
            self.during()
        opt = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
        a = argparse.Namespace(op=op, id=args[0], automatic="--automatic" in args, run=opt.get("run", ""), request=opt.get("request", ""))
        a.run, a.request = opt.get("run"), opt.get("request")
        r = sbpause.command(self.m.home, a, None, NOW, self.m.t3)
        return None if r["state"] == "unavailable" else r


class OnAnotherMachine(Base):
    def setUp(self):
        super().setUp()
        self.here, self.oak = self.machine(), self.machine()
        self.far = Far(self.oak)
        self.oak.delegate("far-1")
        self.oak.sql("DELETE FROM orchestration_v2_projection_subagents")
        d = {"title": "Far work", "prompt": "x", "result": LIMIT, "remoteChild": {"environmentId": "env-oak", "threadId": "far-1", "runId": "far-1:r1"}}
        self.here.sql("INSERT INTO orchestration_v2_projection_subagents VALUES ('task-far','parent',NULL,'app_owned','failed',?,?,?)",
                      iso(NOW - H), iso(NOW - H), json.dumps(d))

    def sweep(self, now=NOW):
        return sbpause.sweep(self.here.home, now, t3=self.here.t3, far=self.far)

    def cancelled(self):
        self.here.cancel_call("task-far", NOW - 60)

    def test_only_after_a_cancellation_and_only_once(self):
        self.sweep()
        self.assertEqual((self.far.asked, self.oak.calls), ([], []))
        self.cancelled()
        self.assertEqual(self.sweep()["off"], ["far-1"])
        self.assertEqual(self.oak.calls, [["thread", "settle", "far-1"]])
        n = len(self.far.asked)
        self.sweep()
        self.assertEqual(len(self.far.asked), n)

    def test_offline_is_asked_again(self):
        self.cancelled()
        self.far.m = None
        self.assertEqual(self.sweep()["left"], 1)
        self.assertIn("On oakbox", sbpause.overview_text(sbpause.overview(self.here.home, NOW, self.far), NOW))
        self.far.m = self.oak
        self.assertEqual(self.sweep()["off"], ["far-1"])

    def test_a_locked_database_there_is_no_answer(self):
        self.cancelled()
        con = sqlite3.connect(self.oak.path, isolation_level=None)
        con.execute("BEGIN EXCLUSIVE")
        try:
            self.assertEqual(sbpause.call_off(self.oak.home, "far-1", NOW, t3=self.oak.t3)["state"], "unavailable")
            self.assertEqual(self.sweep()["off"], [])
        finally:
            con.close()
        self.assertEqual(self.sweep()["off"], ["far-1"], "asked again once it can look")

    def test_a_newer_run_or_request_there_stays(self):
        self.cancelled()
        self.far.during = lambda: self.oak.one("SELECT 1 FROM orchestration_v2_projection_runs WHERE run_id = 'far-1:r2'") or self.oak.run(
            "far-1", at=NOW - 5, n=2, reset=NOW + H)
        self.sweep()
        self.assertEqual(self.oak.calls, [])

    def by_hand(self):
        a = argparse.Namespace(op="cancel", id="task-far", automatic=False, run=None, request=None)
        return sbpause.command(self.here.home, a, self.far, NOW, self.here.t3)

    def test_by_hand_it_is_bound_to_the_same_run_and_request(self):
        self.assertEqual(self.by_hand()["state"], "off")
        self.assertEqual(self.oak.calls, [["thread", "settle", "far-1"]])
        n = len(self.far.asked)
        self.sweep()
        self.assertEqual(len(self.far.asked), n)

    def test_by_hand_newer_work_there_stays(self):
        self.oak.run("far-1", at=NOW - 60, n=2, reset=NOW + H)          # somebody wrote there, and that turn hit the limit too
        self.oak.edit("far-1", limitRecovery={"runId": "far-1:r2", "resetAt": iso(NOW + H), "autoResume": True, "requestId": "command:web:1"})
        self.assertEqual(self.by_hand()["state"], "changed")
        self.assertEqual(self.oak.calls, [])

    def test_by_hand_a_retry_somebody_asked_for_stays(self):
        self.oak.restart("far-1", NOW - 60, status="failed", by="command:web:1", reset=NOW + H)
        self.assertEqual(self.by_hand()["state"], "asked-for")
        self.assertEqual(self.oak.calls, [])

    def test_by_hand_what_changes_in_between_stays(self):
        for change in (lambda m: m.run("far-1", at=NOW - 5, n=2, reset=NOW + H),
                       lambda m: m.edit("far-1", limitRecovery={"runId": "far-1:r1", "resetAt": iso(NOW + 4 * H), "autoResume": True, "requestId": "command:1"})):
            self.setUp()
            self.far.during = lambda: change(self.oak)
            self.assertEqual(self.by_hand()["state"], "changed")
            self.assertEqual(self.oak.calls, [])

    def test_a_request_somebody_made_there_stays(self):
        self.cancelled()
        self.far.during = lambda: self.oak.edit("far-1", limitRecovery={"runId": "far-1:r1", "resetAt": iso(NOW + 4 * H), "autoResume": True, "requestId": "command:web:1"})
        self.sweep()
        self.assertEqual(self.oak.calls, [])

    def test_a_question_there_stays(self):
        self.cancelled()
        self.oak.sql("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('far-1', 'pending', NULL)")
        self.sweep()
        self.assertEqual(self.oak.calls, [])


class NothingByAGuess(Base):
    """What an attack review broke once. A wrong call-off is worse than a missed one."""

    def sweep(self, m, **kw):
        return sbpause.sweep(m.home, NOW, t3=m.t3, **kw)

    def test_retries_with_t3s_own_prompt_are_different_work(self):
        m = self.machine()
        m.delegate("login", prompt="Continue where you left off.")
        m.delegate("logout", at=NOW - 60, status="completed", prompt="Continue where you left off.")
        self.sweep(m)
        self.assertEqual(m.calls, [])

    def test_a_run_that_started_during_the_pass_is_left_alone(self):
        m = self.machine()
        for n in ("a", "b"):
            m.delegate(n)
            m.cancel_call("task-" + n, NOW - 60)

        def t3(args, timeout=30):
            if args[2] == "a" and args[1] == "settle":      # b gets new work, which stops on the limit too, while a is settled
                m.run("b", at=NOW - 5, n=2, reset=NOW + H)
                m.edit("b", limitRecovery={"runId": "b:r2", "resetAt": iso(NOW + H), "autoResume": True, "requestId": "limit-arm:new"})
            return m.t3(args, timeout)
        self.assertEqual(sbpause.sweep(m.home, NOW, t3=t3)["off"], ["a"])
        self.assertEqual(m.calls, [["thread", "settle", "a"]])

    def test_a_settle_that_hit_something_newer_is_reported_and_left(self):
        """Whether the other one wanted it to run or to stop can't be known, so nothing is undone and nothing is sent."""
        for name, newer in (("a run", lambda m: m.run("child", "running", NOW, n=2)),
                            ("a failed run with a restart somebody asked for", lambda m: (m.run("child", at=NOW, n=2, reset=NOW + H), m.edit("child", limitRecovery={
                                "runId": "child:r2", "resetAt": iso(NOW + H), "autoResume": True, "requestId": "command:web:1"}))),
                            ("a restart switched off", lambda m: m.edit("child", limitRecovery={"runId": "child:r1", "resetAt": iso(NOW + 4 * H), "autoResume": False,
                                                                                              "requestId": "command:web:2"})),
                            ("a waiting message", lambda m: m.run("child", "queued", NOW, n=2))):
            with self.subTest(name):
                m = self.machine()
                m.delegate("child")

                def t3(args, timeout=30):
                    newer(m)
                    return m.t3(args, timeout)
                r = sbpause.call_off(m.home, "child", NOW, t3=t3)
                self.assertEqual((r["ok"], r["state"]), (False, "conflict"))
                sbpause.sweep(m.home, NOW + 600, t3=m.t3)
                self.assertEqual([c[1] for c in m.calls], ["settle"])
                d = sbpause.overview(m.home, NOW + 600)
                self.assertEqual([w["thread"] for w in d["conflicts"]], ["child"])
                self.assertIn("If the work is still wanted, write there: child", sbpause.overview_text(d, NOW + 600))

    def test_a_pending_question_is_left_alone(self):
        m = self.machine()
        m.delegate("child")
        m.cancel_call("task-child", NOW - 60)
        m.sql("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('child', 'pending', NULL)")
        self.sweep(m)
        self.assertEqual(sbpause.call_off(m.home, "child", NOW, t3=m.t3)["state"], "question")
        self.assertEqual(m.calls, [])

    def test_only_t3s_own_cancel_of_this_task_after_the_stop_counts(self):
        for name, at, kw in (("another tool", NOW - 60, {"tool": "mcp__other__task_cancel"}), ("failed call", NOW - 60, {"status": "failed"}),
                             ("an error as answer", NOW - 60, {"answer": {"code": "task_not_found", "message": "no"}}),
                             ("half a second before", NOW - H - 0.5 + 0.4, {}), ("the same moment", NOW - H, {})):
            with self.subTest(name):
                m = self.machine()
                m.delegate("child", at=NOW - H)
                m.cancel_call("task-child", at, **kw)
                self.sweep(m)
                self.assertEqual(m.calls, [])
        m = self.machine()
        m.delegate("child", at=NOW - H + 0.2)
        m.cancel_call("task-child", NOW - H + 0.7, tool="t3-code.task_cancel")
        self.assertEqual(self.sweep(m)["off"], ["child"], "half a second after, from Codex")

    def test_a_restart_without_a_known_origin_stays(self):
        for by in (None, "", "command:x"):
            m = self.machine()
            m.delegate("child", by=by)
            m.cancel_call("task-child", NOW - 60)
            self.sweep(m)
            self.assertEqual(m.calls, [], repr(by))

    def test_somebody_restarted_it_after_the_cancellation(self):
        m = self.machine()
        m.delegate("child", at=NOW - 6 * H, reset=NOW - 2 * H)
        m.cancel_call("task-child", NOW - 5 * H)
        m.restart("child", NOW - H, status="failed", by="command:web:1", reset=NOW + 3 * H)
        self.sweep(m)
        self.assertEqual(m.calls, [])
        self.assertIn("cancelled before", sbpause.overview(m.home, NOW)["restarts"][0]["taken_over"])

    def test_a_retry_with_a_task_row_of_its_own(self):
        for status in ("failed", "running"):
            m = self.machine()
            m.delegate("child", at=NOW - 6 * H, reset=NOW - 2 * H)
            m.cancel_call("task-child", NOW - 5 * H)
            m.sql("INSERT INTO orchestration_v2_projection_subagents VALUES ('limit-task','parent','child','app_owned',?,NULL,?,?)", status, iso(NOW - H),
                  json.dumps({"prompt": "Continue where you left off.", "startedAt": iso(NOW - H)}))
            m.restart("child", NOW - H, status=status, reset=NOW + 3 * H, delegatedTaskId="limit-task")
            if status == "failed":
                self.assertEqual(self.sweep(m)["off"], ["child"])
            else:
                row = sbpause.overview(m.home, NOW)["again"][0]
                self.assertEqual(row["task"], "limit-task", "the id that stops what runs now")

    def test_the_run_and_the_request_each_have_to_match(self):
        def ask(m, run, request):
            return sbpause.call_off(m.home, "child", NOW, t3=m.t3, automatic=True, far=True, run=run, request=request)["state"]
        m = self.machine()
        m.delegate("child")
        for run, request in (("child:r0", "limit-arm:x"), ("", "limit-arm:x"), ("child:r1", "limit-arm:old"), ("child:r1", "")):
            self.assertEqual(ask(m, run, request), "changed", (run, request))
        self.assertEqual(m.calls, [])
        self.assertEqual(ask(m, "child:r1", "limit-arm:x"), "off")

    def test_t3s_rule_for_the_latest_run(self):
        """Waiting turns, and cancelled ones that never started, aren't the latest run; the one that ended last is."""
        for name, later in (("cancelled before it started", lambda m: m.run("child", "cancelled", NOW - 60, n=2)),
                            ("ended before", lambda m: m.run("child", "completed", NOW - 2 * H, n=2))):
            with self.subTest(name):
                m = self.machine()
                m.delegate("child")
                later(m)
                self.assertEqual([w["run"] for w in sbpause.overview(m.home, NOW)["restarts"]], ["child:r1"])
                m.cancel_call("task-child", NOW - 30)
                self.assertEqual(self.sweep(m)["off"], ["child"])
        m = self.machine()
        m.delegate("child")
        m.run("child", "queued", NOW - 60, n=2)
        m.cancel_call("task-child", NOW - 30)
        self.sweep(m)
        self.assertEqual(sbpause.call_off(m.home, "child", NOW, t3=m.t3)["state"], "queued")
        self.assertEqual(m.calls, [], "somebody's message waits there")
        self.assertTrue(sbpause.overview(m.home, NOW)["restarts"][0]["queued"])

    def test_after_a_change_of_provider_t3_restarts_nothing(self):
        m = self.machine()
        m.delegate("child")
        m.edit("child", providerInstanceId="codex", modelSelection={"instanceId": "codex", "model": "gpt-6.3-astra"})
        d = sbpause.overview(m.home, NOW)
        self.assertEqual((d["restarts"], [w["thread"] for w in d["stopped"]]), ([], ["child"]))
        self.assertIn("uses another provider now, so T3 won't restart it", sbpause.overview_text(d, NOW))
        self.assertEqual(sbpause.start_note(m.home, "parent", "", "", NOW), "")
        m.edit("child", providerInstanceId="claudeAgent", modelSelection={"instanceId": "claudeAgent", "model": "claude-sonnet-5-5"})
        self.assertEqual(len(sbpause.overview(m.home, NOW)["restarts"]), 1, "another model of the same provider is restarted")

    def by_hand(self, m, ref):
        return sbpause.command(m.home, argparse.Namespace(op="cancel", id=ref, automatic=False, run=None, request=None), None, NOW, m.t3)

    def test_an_old_task_id_doesnt_reach_newer_work(self):
        def wrote(m):          # somebody wrote there, and that turn hit the limit too
            m.run("child", at=NOW - 60, n=2, reset=NOW + H)
            m.edit("child", limitRecovery={"runId": "child:r2", "resetAt": iso(NOW + H), "autoResume": True, "requestId": "command:web:1"})
        for state, newer in (("changed", wrote), ("asked-for", lambda m: m.restart("child", NOW - 60, status="failed", by="command:web:1", reset=NOW + H))):
            with self.subTest(state):
                m = self.machine()
                m.delegate("child")
                newer(m)
                r = self.by_hand(m, "task-child")
                self.assertEqual((r["ok"], r["state"], m.calls), (False, state, []))
                self.assertIn("box paused cancel child", r["message"])
                self.assertEqual(self.by_hand(m, "child")["state"], "off", "the thread's own id means what it is at now")

    def test_what_changes_between_the_lookup_and_the_action_stays(self):
        real = sbpause.call_off
        for ref in ("task-child", "child"):
            for change in (lambda m: m.run("child", at=NOW - 5, n=2, reset=NOW + H),
                           lambda m: m.edit("child", limitRecovery={"runId": "child:r1", "resetAt": iso(NOW + 4 * H), "autoResume": True, "requestId": "command:1"})):
                m = self.machine()
                m.delegate("child")

                def late(*a, **kw):
                    change(m)
                    return real(*a, **kw)
                with unittest.mock.patch.object(sbpause, "call_off", late):
                    r = self.by_hand(m, ref)
                self.assertEqual((r["ok"], r["state"], m.calls), (False, "changed", []))

    def test_an_id_has_to_be_whole(self):
        m = self.machine()
        m.delegate("child-1234567")
        a = argparse.Namespace(op="cancel", id="child-12345", automatic=False, run=None, request=None)
        self.assertEqual(sbpause.command(m.home, a, None, NOW, m.t3)["state"], "unknown")
        self.assertEqual(m.calls, [])
        a.id = "task-child-1234567"
        self.assertTrue(sbpause.command(m.home, a, None, NOW, m.t3)["ok"])


class CouldntLook(Base):
    def test_a_lock_keeps_what_was_known(self):
        m = self.machine()
        m.delegate("child")
        self.assertEqual(len(sbpause.refresh(m.home, NOW)), 1)
        con = sqlite3.connect(m.path, isolation_level=None)
        con.execute("BEGIN EXCLUSIVE")
        try:
            self.assertEqual(len(sbpause.refresh(m.home, NOW + 60)), 1)
            self.assertIsNotNone(sbpause.paused(m.home, "claudeAgent", "", NOW + 60))
            self.assertTrue(sbpause.sweep(m.home, NOW + 60, t3=m.t3)["unavailable"])
            text = sbpause.overview_text(sbpause.overview(m.home, NOW + 60), NOW + 60)
            self.assertIn("can't be read right now", text)
        finally:
            con.close()

    def test_damaged_rows_and_missing_columns(self):
        m = self.machine()
        m.delegate("child")
        m.cancel_call("task-child", NOW - 60)
        for t, cols in (("threads", "('bad',NULL,NULL,'{oops')"), ("runs", f"('bad:r1','bad',1,'failed','{iso(NOW)}','{iso(NOW)}','claudeAgent','{{oops')"),
                        ("turn_items", "('parent','p',1,'dynamic_tool','completed','{task_cancel')"), ("turn_items", "('bad','bad:r1',1,'error','failed','{oops')"),
                        ("subagents", f"('bad','parent','bad','app_owned','failed',NULL,'{iso(NOW)}','[1')")):
            m.sql(f"INSERT INTO orchestration_v2_projection_{t} VALUES {cols};")
        self.assertEqual(sbpause.sweep(m.home, NOW, t3=m.t3)["off"], ["child"])
        m.sql("ALTER TABLE orchestration_v2_projection_runs DROP COLUMN ordinal;")
        self.assertTrue(sbpause.sweep(m.home, NOW + 60, t3=m.t3)["unavailable"])
        self.assertEqual(len(sbpause.refresh(m.home, NOW + 60)), 1)

    def test_a_damaged_state_file_is_put_aside(self):
        m = self.machine()
        path = os.path.join(m.home, sbpause.STATE_REL)
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write('{"work": {"half')
        sbpause.refresh(m.home, NOW)
        self.assertTrue(os.path.exists(path + ".damaged"))


class Readings(Base):
    def used(self, m, read, now=NOW):
        wins = [{"kind": "week", "left": 0.0, "resets_at": NOW + 40 * H, "read_at": read}]
        with unittest.mock.patch("sbrouterusage.read_state", return_value={"subs": {"claudeAgent": {"windows": wins}}}):
            return sbpause.refresh(m.home, now)

    def test_a_turn_that_worked_after_the_reading_ends_it(self):
        m = self.machine()
        m.thread("t")
        m.run("t", "completed", NOW - 60)
        self.assertEqual(self.used(m, NOW - 600), [])
        self.assertEqual([p["at"] for p in self.used(m, NOW - 30)], [NOW - 30], "stamped with when it was read")

    def account(self, m, uuid):
        with open(os.path.join(m.home, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": {"accountUuid": uuid}}, f)

    def test_profile_overrides_never_borrow_the_default_fingerprint(self):
        m = self.machine(account="default")
        profile = os.path.join(m.home, "second")
        os.mkdir(profile)
        instances = {}
        for driver, variable in (("codex", "CODEX_HOME"), ("claudeAgent", "CLAUDE_CONFIG_DIR")):
            instances[driver + "-profile"] = {"driver": driver, "environment": [{"name": variable, "value": profile}]}
        instances["override"] = {"driver": "claudeAgent", "environment": [{"name": "CLAUDE_CODE_OAUTH_TOKEN", "value": "example"}]}
        with open(os.path.join(m.home, ".t3", "userdata", "settings.json"), "w") as f:
            json.dump({"providerInstances": instances}, f)
        with open(os.path.join(profile, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": {"accountUuid": "second"}}, f)
        with open(os.path.join(profile, "auth.json"), "w") as f:
            json.dump({"tokens": {"account_id": "second", "access_token": "example"}}, f)
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(sbpause.allowance(m.home, "override"), "")
            for driver in ("codex", "claudeAgent"):
                expected = sbpause._hash("allowance " + driver, "second")
                self.assertEqual(sbpause.allowance(m.home, driver + "-profile"), expected)
                self.assertNotEqual(sbpause.allowance(m.home, driver), expected)

    def test_a_limit_stays_with_its_account(self):
        m = self.machine(account="ada")
        sbpause.refresh(m.home, NOW - 2 * H)
        m.delegate("child")
        ada = sbpause.export(m.home, NOW)[0]["allowance"]
        self.assertEqual(ada, sbpause.allowance(m.home, "claudeAgent"))
        self.assertIsNotNone(sbpause.paused(m.home, "claudeAgent", "", NOW))
        self.account(m, "bob")
        self.assertIsNone(sbpause.paused(m.home, "claudeAgent", "", NOW + 1), "also within the seconds the last look is good for")
        self.assertEqual(sbpause.export(m.home, NOW + 1), [])
        self.assertEqual(self.used(m, NOW - 60, NOW + 2), [], "a reading of the old account")
        m.delegate("second", at=NOW + 60)
        bob = sbpause.export(m.home, NOW + 120)
        self.assertEqual(len(bob), 1)
        self.assertNotIn(bob[0]["allowance"], ("", ada))

    def test_a_limit_from_before_treehouse_knew_the_account_has_no_owner(self):
        m = self.machine(account="ada")
        m.delegate("child")
        self.assertEqual([p["allowance"] for p in sbpause.export(m.home, NOW)], [""])
        self.assertIsNotNone(sbpause.paused(m.home, "claudeAgent", "", NOW), "here it still counts")

    def test_a_changed_account_counts_even_when_t3_cant_be_read(self):
        m = self.machine(account="ada")
        m.delegate("child")
        sbpause.refresh(m.home, NOW)
        self.account(m, "bob")
        os.rename(m.path, m.path + ".away")
        self.assertIsNone(sbpause.paused(m.home, "claudeAgent", "", NOW + 60))

    def test_rows_from_elsewhere_can_be_anything(self):
        good = {"sign_in": sbpause._hash("sign-in", "s"), "scope": "account", "until": NOW + H, "at": NOW}
        self.assertEqual(sbpause.paused_in([None, 7, {}, good], "s", "m", NOW)["until"], NOW + H)
        for v in (None, 7, "text", {}, {"a": 1}, True, [[]], ["x"]):
            self.assertIsNone(sbpause.paused_in(v, "s", "m", NOW))
        for key in good:
            for v in (None, "x", [], {}, True, float("nan"), float("inf"), -1, 1e300):
                self.assertIsNone(sbpause.paused_in([{**good, key: v}], "s", "m", NOW), (key, v))
            self.assertIsNone(sbpause.paused_in([{k: x for k, x in good.items() if k != key}], "s", "m", NOW), key)
        for extra in ("label", "model", "for", "allowance"):
            for v in (None, 7, [], {"a": []}):
                self.assertIsNotNone(sbpause.paused_in([{**good, extra: v}], "s", "m", NOW))

    def test_what_is_exported_is_understood_there(self):
        m = self.machine(proxy="http://100.64.0.7:8317")
        with unittest.mock.patch("sbrouterusage._is_own_url", return_value=True):
            m.delegate("child", inst="pool", model="pro/claude-opus-5-5")
            rows = json.loads(json.dumps(sbpause.export(m.home, NOW)))
        self.assertIn("pro/claude-opus-5-5", sbpause.paused_in(rows, "pool", "pro/claude-opus-5-5", NOW)["why"])
        self.assertIsNone(sbpause.paused_in(rows, "pool", "all", NOW))
        self.assertIsNone(sbpause.paused_in(rows, "other", "pro/claude-opus-5-5", NOW))

    def test_a_private_label_and_control_characters(self):
        m = self.machine()
        path = os.path.join(m.home, ".t3", "userdata", "settings.json")
        with open(path, "w") as f:
            json.dump({"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "displayName": "ada@example.net"}}}, f)
        m.delegate("child", title="Nice\n\x1b[31mred\u202e")
        self.assertNotIn("ada@example.net", json.dumps(sbpause.export(m.home, NOW)))
        for text in (sbpause.overview_text(sbpause.overview(m.home, NOW), NOW), sbpause.start_note(m.home, "parent", "codex", "", NOW)):
            self.assertIn("Nice [31mred", text)
            self.assertNotRegex(text, "[\x1b\u202e]")


class TimeBudget(Base):
    def crowd(self, n):
        m = self.machine()
        for i in range(n):
            m.delegate(f"c{i:03d}")
            m.cancel_call(f"task-c{i:03d}", NOW - 60)
        return m

    def test_one_look_however_many_delegates(self):
        m, whole, real = self.machine(), [], sbpause.Look
        for i in range(40):
            m.delegate(f"c{i:03d}")

        def look(home, now, thread=""):
            whole.append(thread)
            return real(home, now, thread)
        with unittest.mock.patch.object(sbpause, "Look", look):
            sbpause.sweep(m.home, NOW, t3=m.t3)
        self.assertEqual(whole, [""])

    def test_the_rest_waits_and_has_its_turn(self):
        m, clock = self.crowd(6), [0.0]

        def t3(args, timeout=30):
            clock[0] += 30
            return m.t3(args, timeout)
        done = []
        for i in range(4):
            r = sbpause.sweep(m.home, NOW + i, t3=t3, budget=60, tick=lambda: clock[0])
            done += r["off"]
        self.assertEqual(sorted(done), [f"c{i:03d}" for i in range(6)])

    def test_one_that_never_works_keeps_nobody_waiting(self):
        m, clock = self.crowd(3), [0.0]

        def t3(args, timeout=30):
            if args[2] == "c000":
                clock[0] += 30
                return -1, {}, "TimeoutExpired"
            return m.t3(args, timeout)
        self.assertEqual(sbpause.sweep(m.home, NOW, t3=t3, tick=lambda: clock[0])["off"], ["c001", "c002"])
        for tight in (1, 2):         # with time for one only, the others go before it the next time
            m, clock = self.crowd(2), [0.0]
            sbpause.sweep(m.home, NOW, t3=t3, budget=20, tick=lambda: clock[0])
            clock[0] = 0.0
            self.assertEqual(sbpause.sweep(m.home, NOW + tight, t3=t3, budget=20, tick=lambda: clock[0])["off"], ["c001"])


class SlowMachines(Base):
    """Slow call-offs on another machine, or here, never keep the next one from its turn."""

    def far_rows(self, m, *names):
        for n in names:
            m.sql("INSERT INTO orchestration_v2_projection_subagents VALUES (?,'parent',NULL,'app_owned','failed',?,?,?)", "task-" + n, iso(NOW - H), iso(NOW - H),
                  json.dumps({"title": n, "prompt": n, "result": LIMIT, "remoteChild": {"environmentId": "env-oak", "threadId": n, "runId": n + ":r1"}}))
            m.cancel_call("task-" + n, NOW - 60)

    def slow(self, clock, tried):
        class Slow(Far):
            def ask(self, name, op, *args, timeout=20):
                if op == "list":
                    return {"restarts": [{"thread": n, "run": n + ":r1", "request": "limit-arm:x", "chain": [n + ":r1"], "plan": NOW + H, "pure": True} for n in "abc"]}
                tried.append(args[0])
                clock[0] += timeout
        return Slow()

    def test_only_what_was_tried_goes_behind(self):
        m, clock, tried = self.machine(), [0.0], []
        self.far_rows(m, "a", "b", "c")
        far = self.slow(clock, tried)
        self.assertEqual(sbpause.sweep(m.home, NOW, t3=m.t3, far=far, tick=lambda: clock[0])["left"], 3)
        self.assertEqual(tried, ["a", "b"])
        self.assertNotIn("c:c:r1", sbpause.read_state(m.home)["work"])
        sbpause.sweep(m.home, NOW + 600, t3=m.t3, far=far, tick=lambda: clock[0])
        self.assertEqual(tried[2], "c")

    def test_slow_ones_here_leave_time_for_the_other_machines(self):
        m, clock, tried = self.machine(), [0.0], []
        for n in ("x", "y", "z", "w"):
            m.delegate(n)
            m.cancel_call("task-" + n, NOW - 60)
        self.far_rows(m, "a")

        def t3(args, timeout=30):
            clock[0] += timeout
            return -1, {}, "TimeoutExpired"
        sbpause.sweep(m.home, NOW, t3=t3, far=self.slow(clock, tried), tick=lambda: clock[0])
        self.assertEqual(tried, ["a"])


class T3StaysUntouched(Base):
    def test_the_database_is_only_opened_read_only(self):
        m, seen, real = self.machine(), [], sqlite3.connect

        def connect(path, *a, **kw):
            seen.append(path)
            return real(path, *a, **kw)
        m.delegate("child")
        with unittest.mock.patch("sqlite3.connect", connect):
            sbpause.overview(m.home, NOW)
            sbpause.Look(m.home, NOW, "child")
        self.assertTrue(seen)
        self.assertEqual([p for p in seen if not p.endswith("?mode=ro")], [])


if __name__ == "__main__":
    unittest.main()
