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
            CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT, payload_json TEXT, search_text TEXT);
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
            if args[1] == "unsettle":
                self.edit(tid, settledOverride="active")
            if args[1] == "send":
                self.sql("INSERT INTO orchestration_v2_projection_messages VALUES ('m',?,'{}',?)", tid, args[3])
                self.run(tid, "running", NOW + 5 * H, n=2)
        return 0, {}, ""

    def sent(self):
        return [a for a in self.calls if a[1] == "send"]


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
        self.assertIn("box paused resume child", sbpause.overview_text(sbpause.overview(off.home, NOW), NOW))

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


class GoingOn(Base):
    def test_a_timeout_is_never_repeated(self):
        m = self.machine()
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)
        late, tries = NOW + 4 * H + 60, []

        def slow(a, timeout=0):
            if a[1] == "show":
                return 0, {}, ""
            tries.append(a)
            return -1, {}, "TimeoutExpired"
        self.assertEqual(sbpause.resume_due(m.home, late, slow), [("child", "unsure")])
        self.assertEqual(sbpause.resume_due(m.home, late + 60, slow), [])
        self.assertEqual(len(tries), 1)
        self.assertEqual(sbpause.want(m.home, "child", late + 90)["state"], "unsure")

    def test_what_t3_restarts_is_left_to_t3(self):
        m = self.machine()
        m.delegate("child")
        self.assertEqual(sbpause.want(m.home, "child", NOW)["state"], "t3")
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [])
        self.assertEqual(m.sent(), [])

    def test_work_that_was_taken_over_meanwhile_does_not_go_on(self):
        m = self.machine()
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)
        m.cancel_call("task-child", NOW + 60)
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [("child", "off")])
        self.assertEqual(m.sent(), [])
        self.assertIn("Asked to go on, but it didn't", sbpause.overview_text(sbpause.overview(m.home, NOW + 5 * H), NOW + 5 * H))

    def test_after_an_unconfirmed_reset_one_goes_first(self):
        m = self.machine()
        for n in ("a", "b"):
            m.delegate(n, armed=False)
            sbpause.want(m.home, n, NOW)
        late = NOW + 4 * H + 60
        self.assertEqual(len(sbpause.resume_due(m.home, late, m.t3)), 1)
        self.assertEqual(sbpause.resume_due(m.home, late + 60, m.t3), [])
        m.sql("UPDATE orchestration_v2_projection_runs SET status = 'completed' WHERE run_id = 'a:r2'")
        self.assertEqual(sbpause.resume_due(m.home, late + H, m.t3), [("b", "sent")])


class SharedAllowance(Base):
    """Two machines on allowance A, one on B. A is used up, B is full, two reset notices come at once, one machine is offline."""

    def test_one_resume_and_no_start_where_there_is_no_room(self):
        birch, oak, elm = self.machine(account="A"), self.machine(account="A"), self.machine(account="B")
        full = {"elm": True}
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

        sbpause.want(birch.home, "work", NOW)
        self.assertEqual(sbpause.resume_due(birch.home, NOW + H, birch.t3), [], "not before the reset")
        late = NOW + 4 * H + 60
        self.assertEqual(sbpause.resume_due(birch.home, late, birch.t3, room=lambda: False), [], "no free place, no start")
        self.assertEqual(birch.calls, [])

        # oak is offline: nothing is asked of it. Both notices reach birch in the same moment.
        gate, got, sends = threading.Barrier(2), [], []

        def notice():
            gate.wait()
            got.extend(sbpause.resume_due(birch.home, late, slow))

        def slow(args, timeout=30):     # T3 takes a moment: the other notice looks while nothing is written yet
            if args[1] != "send":
                return 0, {}, ""
            sends.append(args)
            time.sleep(0.4)
            return birch.t3(args, timeout)
        ts = [threading.Thread(target=notice) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(sends), 1)
        self.assertEqual([s for _, s in got if s == "sent"], ["sent"] * len(got))
        self.assertIn(sbpause._marker("work:work:r1"), birch.sent()[0][3])
        for later in (late + 60, late + H):
            sbpause.sweep(birch.home, later, birch.t3)
        self.assertEqual(len(birch.sent()), 1, "a late notice changes nothing")
        self.assertEqual((oak.calls, elm.calls), ([], []))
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

    def test_a_request_somebody_made_there_stays(self):
        self.cancelled()
        self.far.during = lambda: self.oak.edit("far-1", limitRecovery={"runId": "far-1:r1", "resetAt": iso(NOW + 4 * H), "autoResume": True, "requestId": "command:web:1"})
        self.sweep()
        self.assertEqual(self.oak.calls, [])

    def test_a_resume_asked_for_there_stays(self):
        self.cancelled()
        sbpause.want(self.oak.home, "far-1", NOW - 90)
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

    def test_a_settle_that_hit_something_newer_is_taken_back(self):
        for name, newer, state in (("a run", lambda m: m.run("child", "running", NOW, n=2), "started"),
                                   ("a request", lambda m: m.edit("child", limitRecovery={"runId": "child:r1", "resetAt": iso(NOW + 4 * H), "autoResume": True,
                                                                                         "requestId": "command:web:1"}), "wanted"),
                                   ("a resume", lambda m: sbpause.want(m.home, "child", NOW + 1), "wanted")):
            with self.subTest(name):
                m = self.machine()
                m.delegate("child")

                def t3(args, timeout=30):
                    if args[1] == "settle":
                        newer(m)
                    return m.t3(args, timeout)
                self.assertEqual(sbpause.call_off(m.home, "child", NOW, t3=t3)["state"], state)
                self.assertEqual([c[1] for c in m.calls], ["settle", "unsettle"])
                self.assertEqual(sbpause.read_state(m.home)["work"]["child:child:r1"]["state"], state)

    def test_a_settle_whose_process_died_is_finished_later(self):
        m = self.machine()
        m.delegate("child")

        class Died(BaseException):
            pass

        def t3(args, timeout=30):
            m.run("child", "running", NOW, n=2)
            m.t3(args, timeout)
            raise Died
        with self.assertRaises(Died):
            sbpause.call_off(m.home, "child", NOW, t3=t3)
        sbpause.sweep(m.home, NOW + 600, t3=m.t3)
        self.assertEqual([c[1] for c in m.calls], ["settle", "unsettle"])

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

    def test_an_id_has_to_be_whole(self):
        m = self.machine()
        m.delegate("child-1234567")
        a = argparse.Namespace(op="cancel", id="child-12345", automatic=False, run="", request="")
        self.assertEqual(sbpause.command(m.home, a, None, NOW, m.t3)["state"], "unknown")
        self.assertEqual(m.calls, [])
        a.id = "task-child-1234567"
        self.assertTrue(sbpause.command(m.home, a, None, NOW, m.t3)["ok"])


class AWishToGoOnWins(Base):
    def test_archived_parent_and_failed_pickup_dont_drop_it(self):
        m = self.machine()
        m.delegate("child", armed=False)
        m.thread("parent", archived=iso(NOW))
        sbroutermoves.append_journal(m.home, {"key": "child:child:r1", "state": "done", "new_thread_id": "new"})
        m.thread("new")
        m.run("new", at=NOW - 10)
        sbpause.want(m.home, "child", NOW)
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [("child", "sent")])

    def test_newer_than_the_cancellation(self):
        m = self.machine()
        m.delegate("child", armed=False)
        m.cancel_call("task-child", NOW - 60)
        sbpause.want(m.home, "child", NOW)
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [("child", "sent")])
        m = self.machine()
        m.delegate("child")
        m.cancel_call("task-child", NOW - 60)
        sbpause.want(m.home, "child", NOW)
        self.assertEqual(sbpause.sweep(m.home, NOW + 1, t3=m.t3)["off"], [])
        self.assertEqual(m.calls, [])

    def late(self, m, change):
        """A T3 where something happens between the claim and the send."""
        def t3(args, timeout=30):
            if args[1] == "show":
                change()
                return 0, {}, ""
            return m.t3(args, timeout)
        return t3

    def test_t3_or_a_person_was_faster(self):
        for change in (lambda m: m.edit("child", limitRecovery={"runId": "child:r1", "resetAt": iso(NOW + 5 * H), "autoResume": True, "requestId": "command:1"}),
                       lambda m: m.run("child", "running", NOW + 4 * H, n=2),
                       lambda m: m.sql("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('child', 'pending', NULL)")):
            m = self.machine()
            m.delegate("child", armed=False)
            sbpause.want(m.home, "child", NOW)
            sbpause.resume_due(m.home, NOW + 4 * H + 60, self.late(m, lambda: change(m)))
            self.assertEqual(m.sent(), [])

    def test_an_unclear_error_is_never_repeated(self):
        m, tries = self.machine(), []
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)

        def t3(args, timeout=30):
            if args[1] == "send":
                tries.append(args)
                return 1, {}, "socket hang up"
            return 0, {}, ""
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, t3), [("child", "unsure")])
        for i in range(3):
            sbpause.resume_due(m.home, NOW + 6 * H + i, t3)
        self.assertEqual(len(tries), 1)

    def test_t3_asleep_loses_nothing(self):
        m = self.machine()
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, lambda a, timeout=0: (1, {}, "no server")), [])
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [("child", "sent")])

    def test_cancelling_while_it_is_being_sent_is_said_honestly(self):
        m, got = self.machine(), []
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)

        def t3(args, timeout=30):
            if args[1] == "send":
                got.append(sbpause.call_off(m.home, "child", NOW + 5 * H, t3=m.t3))
            return m.t3(args, timeout)
        sbpause.resume_due(m.home, NOW + 5 * H, t3)
        self.assertEqual((got[0]["ok"], got[0]["state"]), (False, "sending"))

    def test_another_models_success_doesnt_release_them_all(self):
        m = self.machine()
        for n in ("a", "b", "c"):
            m.delegate(n, armed=False)
            sbpause.want(m.home, n, NOW)
        m.thread("t2")
        m.run("t2", "completed", NOW + H, model="claude-sonnet-5-5")
        self.assertEqual(len(sbpause.resume_due(m.home, NOW + 4 * H + 60, m.t3)), 1)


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

    def test_a_clock_jump_forgets_no_open_work(self):
        m = self.machine()
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)
        sbpause.sweep(m.home, NOW + 10 * 86400, t3=m.t3, room=lambda: False)
        self.assertEqual(sbpause.read_state(m.home)["work"]["child:child:r1"]["state"], "wanted")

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

    def test_a_t3_that_hangs_ends_the_pass_and_everybody_gets_a_turn(self):
        m, tried = self.crowd(4), []

        def t3(args, timeout=30):
            tried.append(args[2])
            return -1, {}, "TimeoutExpired"
        for i in range(4):
            r = sbpause.sweep(m.home, NOW + i, t3=t3)
            self.assertEqual(r["left"], 3)
        self.assertEqual(sorted(tried), ["c000", "c001", "c002", "c003"])


class T3StaysUntouched(Base):
    def test_the_database_is_only_opened_read_only(self):
        m, seen, real = self.machine(), [], sqlite3.connect

        def connect(path, *a, **kw):
            seen.append(path)
            return real(path, *a, **kw)
        m.delegate("child")
        with unittest.mock.patch("sqlite3.connect", connect):
            sbpause.overview(m.home, NOW)
            sbpause.Look(m.home, NOW, "child").told("x")
        self.assertTrue(seen)
        self.assertEqual([p for p in seen if not p.endswith("?mode=ro")], [])


if __name__ == "__main__":
    unittest.main()
