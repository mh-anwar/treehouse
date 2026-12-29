"""Work that waits for a usage limit (lib/sbpause.py): what is used up, which restarts are called off and which never are,
delegates T3 holds back, and one resume for any number of reset notices. Made-up T3 databases. Stdlib only."""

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
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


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

    def cancel_call(self, task, at):
        self.sql("INSERT INTO orchestration_v2_projection_turn_items VALUES ('parent','p1',1,'dynamic_tool','completed',?)", json.dumps(
            {"toolName": "mcp__t3-code__task_cancel", "input": {"taskId": task}, "startedAt": iso(at), "output": {"content": '{"status":"failed"}'}}))

    def t3(self, args, timeout=30):
        with self.lock:
            self.calls.append(args)
            tid = args[2]
            if args[1] == "settle":
                d = json.loads(self.one("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", tid)[0])
                d["settledOverride"] = "settled"
                self.sql("UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?", json.dumps(d), tid)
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
        m.run("child", at=NOW - H, n=2, reset=NOW + 3 * H, usageLimitContinuationOfRunId="child:r1")
        d = json.loads(m.one("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = 'child'")[0])
        d["limitRecovery"] = {"runId": "child:r2", "resetAt": iso(NOW + 3 * H), "autoResume": True}
        m.thread("child", **d)
        self.assertEqual(self.sweep(m)["off"], ["child"])

    def test_the_same_task_finished_by_a_later_delegate(self):
        m = self.machine()
        m.delegate("child", prompt="Fix the login")
        m.delegate("second", at=NOW - 600, status="completed", prompt="Fix the login")
        self.assertEqual(self.sweep(m)["off"], ["child"])

    def test_unsure_is_told_and_never_acted_on(self):
        for name, after in {
            "same task, still running": lambda m: m.delegate("second", at=NOW - 600, status="running", prompt="Fix the login"),
            "same title, other words": lambda m: m.delegate("second", at=NOW - 600, status="completed", prompt="Other", title="child"),
            "parent settled": lambda m: m.thread("parent", settledOverride="settled"),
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

    def test_archived_parent_and_a_hand_over(self):
        m = self.machine()
        m.delegate("child")
        sbpause.hand_over(m.home, "child", "child:r1", "another agent has the task")
        self.assertEqual(self.sweep(m)["off"], ["child"])
        m = self.machine()
        m.delegate("child")
        m.thread("parent", archived=iso(NOW))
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
        m.run("child", "running", NOW - 30, n=2, usageLimitContinuationOfRunId="child:r1")
        self.assertEqual(sbpause.call_off(m.home, "child", NOW, t3=m.t3)["state"], "started")
        self.assertEqual(m.calls, [])
        self.assertIn("Stop it: task_cancel task-child", sbpause.overview_text(sbpause.overview(m.home, NOW), NOW))

    def test_a_settle_that_did_nothing_is_not_called_done(self):
        m = self.machine()
        m.delegate("child")
        r = sbpause.call_off(m.home, "child", NOW, t3=lambda a, timeout=0: (1, {}, "no server"))
        self.assertEqual((r["ok"], r["state"]), (False, "failed"))
        self.assertEqual(sbpause.overview(m.home, NOW)["restarts"][0]["thread"], "child")

    def test_a_delegate_on_another_machine(self):
        class Far:
            answer, asked = None, []

            def name(self, env):
                return {"env-oak": "oakbox"}.get(env, "")

            def ask(self, name, *args):
                self.asked.append((name, *args))
                return self.answer
        m, far = self.machine(), Far()
        m.sql("INSERT INTO orchestration_v2_projection_subagents VALUES ('task-far','parent',NULL,'app_owned','failed',?,?,?)", iso(NOW - H), iso(NOW - H),
              json.dumps({"title": "Far work", "prompt": "x", "result": LIMIT, "remoteChild": {"environmentId": "env-oak", "threadId": "far-1", "runId": "r"}}))
        self.sweep(m, far=far)
        self.assertEqual(far.asked, [], "nobody took it over")
        m.cancel_call("task-far", NOW - 60)
        self.assertEqual(self.sweep(m, far=far)["asked"], ["far-1"])      # that machine is offline
        self.assertIn("On oakbox", sbpause.overview_text(sbpause.overview(m.home, NOW, far), NOW))
        far.answer = {"ok": True, "state": "off"}
        self.assertEqual(self.sweep(m, far=far)["off"], ["far-1"])
        n = len(far.asked)
        self.sweep(m, far=far)
        self.assertEqual(len(far.asked), n, "answered: not asked again")
        self.assertEqual(far.asked[0], ("oakbox", "cancel", "far-1", "--automatic"))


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
        for w in ("uuid-of-ada", "child", "Secret", LIMIT):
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

    def test_work_that_was_taken_over_meanwhile_does_not_go_on(self):
        m = self.machine()
        m.delegate("child", armed=False)
        sbpause.want(m.home, "child", NOW)
        m.cancel_call("task-child", NOW + 60)
        self.assertEqual(sbpause.resume_due(m.home, NOW + 5 * H, m.t3), [("child", "off")])
        self.assertEqual(m.calls, [])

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


class T3StaysUntouched(Base):
    def test_the_database_is_opened_read_only(self):
        m = self.machine()
        con = sbpause._open(m.home)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM orchestration_v2_projection_runs")
        con.close()
        self.assertEqual(sbroutermoves.db_path(m.home), m.path)


if __name__ == "__main__":
    unittest.main()
