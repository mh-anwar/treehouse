"""Real board locks and Git refs, no network, worker or service."""

import contextlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbteam as team  # noqa: E402
import sbteamattempt as attempts  # noqa: E402


def _race(folder, start, answers, event):
    start.wait(10)
    try:
        answers.put(team.append(folder, event))
    except ValueError as err:
        answers.put(str(err))


class AttemptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, SHAREDBOX_TEAMS=tmp.name, BOX_TEAM="alpha",
                              HOME=tmp.name, T3CODE_THREAD_ID="", BOX_TEAM_AS="")
        env.start()
        self.addCleanup(env.stop)
        self.folder = Path(tmp.name, "alpha")
        self.folder.mkdir()
        self.board = self.folder / team.BOARD
        self.board.touch()
        self.repo = self.folder / team.REPO
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", self.repo], check=True)
        self.tree = self.git("mktree")
        self.base = self.commit("base")
        self.git("update-ref", "refs/heads/main", self.base)
        self.post(type="task", text="Build a page")

    def git(self, *args, data=""):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=Alice", "-c", "user.email=alice@example.net",
                               *args], check=True, capture_output=True, input=data, text=True).stdout.strip()

    def commit(self, message, parent=None):
        return self.git("commit-tree", self.tree, "-m", message, *(["-p", parent] if parent else []))

    def push(self, branch, message="build"):
        blob = self.git("hash-object", "-w", "--stdin", data=message)
        path = "test.txt" if message == "tests" else "page.txt"
        tree = self.git("mktree", data=f"100644 blob {blob}\t{path}\n")
        commit = self.git("commit-tree", tree, "-p", self.base, "-m", message)
        self.git("update-ref", "refs/heads/" + branch, commit)
        return commit

    def post(self, **kw):
        return team.append(self.folder, {"by": "alice", **kw})

    def event(self, op, **kw):
        return dict({"type": "attempt", "task": 1, "by": "alice", "op": op, "stage": "build"}, **kw)

    def start(self, launch="first", **kw):
        return self.post(**self.event("start", base=self.base, launch=launch, **kw))

    def state(self):
        return team.fold(team.read_events(self.folder)[0])

    def task(self):
        return self.state()["tasks"][1]

    def cli(self, *args, user="alice", label="", ok=True, thread=""):
        out = io.StringIO()
        with mock.patch.object(team, "me", return_value=user), mock.patch.dict(os.environ, T3CODE_THREAD_ID=thread), \
                contextlib.redirect_stdout(out):
            status = team.main(["--as", label, *map(str, args), "--json"], {})
        self.assertEqual(status, 0 if ok else 1, out.getvalue())
        return json.loads(out.getvalue())

    def race(self, *events):
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(len(events)), ctx.Queue()
        workers = [ctx.Process(target=_race, args=(self.folder, barrier, results, e)) for e in events]
        for worker in workers:
            worker.start()
        answers = [results.get(timeout=20) for _ in workers]
        for worker in workers:
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
        return [a for a in answers if isinstance(a, dict)]

    def test_two_claims_two_takeovers_late_worker_and_replayed_launch(self):
        starts = [self.event("start", launch=w, worker=w, base=self.base) for w in ("alice", "bob")]
        winner, = self.race(*starts)
        self.assertEqual(winner["gen"], 1)
        old = winner["worker"]
        self.post(**self.event("fail", gen=1, by=old))
        late = self.commit("late", self.base)
        takeovers = [self.event("takeover", gen=1, launch=x, worker="ada") for x in ("next", "retry")]
        replacement, = self.race(*takeovers, dict(type="done", task=1, gen=1, by=old, commit=late))
        self.assertEqual(replacement["gen"], 2)
        for kind in ("done", "release", "attempt", "attempt"):
            with self.assertRaises(ValueError):
                self.post(type=kind, task=1, by=old, stage="build", op="publish", gen=1, commit=late)
        k = self.task()
        self.assertEqual(k["attempts"][0]["late"], [late])
        self.assertEqual((k["owner"], k["state"]), ("ada", "claimed"))
        self.assertEqual(attempts.current(k)["gen"], 2)
        self.assertEqual(attempts.published(k), "")
        before = self.board.read_bytes()
        self.assertEqual(self.start(winner["launch"], worker=old), dict(winner, replayed=True))
        replay = self.post(**self.event("takeover", gen=1, launch=replacement["launch"], worker="ada"))
        self.assertEqual(replay, dict(replacement, replayed=True))
        self.assertEqual(self.board.read_bytes(), before)

    def test_simultaneous_identical_launch(self):
        request = self.event("start", base=self.base, launch="same")
        first, duplicate = self.race(request, request)
        self.assertEqual(sum(x.pop("replayed", False) for x in (first, duplicate)), 1)
        self.assertEqual(first, duplicate)
        self.assertEqual(len(self.task()["attempts"]), 1)
        self.assertEqual(team.last_id(self.folder), 2)

    def test_expiry_partition_and_clock_skew_are_not_permission(self):
        with mock.patch("time.time", return_value=100):
            self.start(ttl=10, ts=1e12)
        self.assertEqual(attempts.current(self.task())["until"], 110)
        with mock.patch("time.time", return_value=111):
            self.assertEqual(self.cli("attempt", "show", 1)["attempt"]["state"], "uncertain")
            before = self.board.read_bytes()
            self.assertEqual(self.cli("recover")["rows"][0]["status"], "uncertain")
            self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "retry", "--child", "unknown", ok=False)
            self.cli("attempt", "renew", 1, "--gen", 1, user="bob", ok=False)
            self.cli("attempt", "renew", 1, "--gen", 2, ok=False)
            self.cli("attempt", "renew", 1, "--gen", 1, "--launch", "wrong", ok=False)
            self.assertEqual(self.board.read_bytes(), before)
            self.post(**self.event("renew", gen=1, ttl=30, ts=-1000))
            self.assertEqual(attempts.current(self.task())["until"], 141)
            self.assertEqual(self.cli("recover")["rows"][0]["status"], "waiting")
            self.cli("attempt", "uncertain", 1, "--gen", 1)
            self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "retry", ok=False)
        self.post(type="msg", ts=142)
        self.assertEqual(attempts.current(self.task())["state"], "uncertain")

    def test_interrupted_before_launch_during_execution_and_unavailable_repository(self):
        self.start(worker="bob")
        retry = ("attempt", "takeover", 1, "--gen", 1, "--launch", "second")
        self.cli(*retry, "--child", "not-started", user="ada", ok=False)
        self.cli(*retry, "--child", "running", ok=False)
        self.cli("attempt", "fail", 1, "--gen", 1, ok=False)
        self.cli("attempt", "fail", 1, "--gen", 1, "--child", "not-started")
        self.assertEqual(self.cli("recover")["rows"][0]["status"], "retryable")
        self.repo.rename(self.repo.with_suffix(".away"))
        before = self.board.read_bytes()
        self.cli(*retry, ok=False)
        self.assertEqual(self.cli("recover")["rows"][0]["status"], "uncertain")
        self.assertEqual(self.board.read_bytes(), before)
        self.repo.with_suffix(".away").rename(self.repo)
        self.assertEqual(self.cli(*retry)["attempt"]["gen"], 2)
        self.cli("attempt", "fail", 1, "--gen", 2)
        self.assertEqual(self.cli("recover")["rows"][0]["status"], "retryable")

    def test_interrupted_after_push_even_when_worker_was_reported_failed(self):
        self.start(out="topic/page", worker="bob")
        self.post(**self.event("fail", by="bob", gen=1))
        tip = self.push("topic/page")
        before = self.board.read_bytes()
        row, = self.cli("recover")["rows"]
        self.assertEqual((row["commit"], row["status"]), (tip, "verify"))
        self.assertEqual(before, self.board.read_bytes())
        retry = ("attempt", "takeover", 1, "--gen", 1, "--launch", "retry")
        self.cli(*retry, "--out", "/home/ada/private")
        self.assertNotIn("/home", self.board.read_text())
        self.assertEqual(self.cli(*retry)["attempt"]["commit"], tip)
        self.assertEqual(attempts.published(self.task()), tip)
        self.assertEqual(len(self.task()["attempts"]), 1)
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", tip, user="bob")
        self.assertEqual(team.last_id(self.folder), 4)

    def test_reachable_commit_even_when_output_branch_disappeared(self):
        self.start()
        commit = self.push("other")
        self.git("update-ref", "refs/heads/other", self.commit("later", commit))
        self.cli("attempt", "renew", 1, "--gen", 1, "--commit", commit)
        self.assertEqual(self.cli("recover")["rows"][0]["commit"], commit)
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "next")
        self.assertEqual(attempts.published(self.task()), commit)

    def test_interrupted_after_integration_and_before_acknowledgement(self):
        self.start()
        commit = self.commit("unpublished", self.base)
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", commit, ok=False)
        self.git("update-ref", "refs/heads/main", commit)
        self.cli("attempt", "takeover", 1, "--gen", 1, "--commit", commit, "--launch", "retry")
        self.assertEqual(attempts.published(self.task()), commit)
        with self.assertRaises(ValueError):
            self.post(**self.event("accept", gen=2, commit=commit))
        with self.assertRaises(ValueError):
            self.post(**self.event("accept", gen=1, commit=self.base))
        accepted = self.event("accept", gen=1, commit=commit)
        first, second = self.race(accepted, accepted)
        self.assertEqual(first, second)
        self.assertEqual(attempts.current(self.task())["state"], "accepted")
        self.assertEqual(len([e for e in team.read_events(self.folder)[0] if e.get("op") == "accept"]), 1)
        self.assertEqual(self.cli("recover")["rows"], [])

    def test_legacy_claims_mixed_with_staged_work(self):
        self.post(type="claim", task=1)
        self.start("tests", stage="test", by="bob")
        self.assertEqual(self.task()["owner"], "alice")
        with self.assertRaises(ValueError):
            self.start("build", by="bob")
        self.start("build", worker="ada")
        self.post(type="progress", task=1, by="bob", text="Checking the page")
        self.assertEqual(self.task()["owner"], "alice")
        self.assertEqual(attempts.current(self.task())["who"], "ada")
        for op in ("claim", "release", "done"):
            with self.assertRaises(ValueError):
                self.post(type=op, task=1, by="bob", steal=True)
        manual = self.post(type="task", text="Other task")["id"]
        self.post(type="claim", task=manual)
        self.post(type="claim", task=manual, by="bob", steal=True)
        self.post(type="release", task=manual, by="bob")
        self.post(type="done", task=manual)
        self.assertEqual(self.state()["tasks"][manual]["state"], "done")

    def test_decision_waits_for_original_participant_after_ownership_change(self):
        self.start(worker="bob/build")
        who = dict(user="bob", label="build", thread="private-thread-one")
        key = [1, "--gen", 1, "--decision", 9]
        ask = self.cli("handoff", "ask", *key, **who)
        self.assertEqual(self.cli("handoff", "ask", *key, **who), ask)
        self.post(type="progress", task=1, by="ada", text="Checking dependencies")
        reply = self.cli("handoff", "reply", *key, "--answer", "approved")
        self.post(**self.event("takeover", gen=1, launch="new", worker="ada", child="failed"))
        self.assertEqual(self.task()["owner"], "ada")
        self.assertEqual(self.cli("handoff", "reply", *key, "--answer", "approved"), reply)
        self.cli("handoff", "reply", *key, "--answer", "declined", ok=False)
        self.cli("handoff", "receive", *key, user="ada", ok=False)
        self.cli("handoff", "receive", *key, user="bob", label="build", thread="private-thread-two", ok=False)
        self.cli("handoff", "receive", *key, user="bob", ok=False)
        pending, = self.cli("recover")["decisions"]
        self.assertEqual(pending["recipient"], "bob/build")
        self.assertNotIn("answer", pending)
        self.assertEqual(self.cli("handoff", "receive", *key, **who)["answer"], "approved")
        self.assertEqual(self.cli("handoff", "receive", *key, **who)["answered_by"], "alice")
        self.assertFalse(self.cli("recover")["decisions"])
        self.assertNotIn("private-thread", self.board.read_text())
        self.assertFalse(any(team.relevant(e, "bob", "default") for e in team.read_events(self.folder)[0]
                             if e["type"] == "handoff"))
        path = next((self.folder.parent / ".sharedbox/team/alpha").glob("decision-*"))
        self.assertEqual(json.loads(path.read_text()), who["thread"])
        self.assertEqual(path.parent.stat().st_mode & 0o077, 0)

    def test_explicit_redirect_and_distinct_roles(self):
        self.start()
        self.start("tester", stage="test", by="bob")
        key = [1, "--gen", 1, "--decision", 5]
        self.cli("handoff", "ask", *key)
        self.cli("handoff", "ask", *key, "--stage", "test", user="bob")
        self.assertEqual(len(self.cli("recover")["decisions"]), 2)
        self.cli("handoff", "reply", *key, "--answer", "revise", user="bob")
        self.cli("handoff", "redirect", *key, "--recipient", "ada/review", user="bob", ok=False)
        self.cli("handoff", "redirect", *key, "--recipient", "ada/review")
        self.cli("handoff", "receive", *key, ok=False)
        self.cli("handoff", "receive", *key, user="ada", ok=False)
        self.assertEqual(self.cli("handoff", "receive", *key, user="ada", label="review")["answer"], "revise")
        remaining, = self.cli("recover")["decisions"]
        self.assertEqual(remaining["role"], "tester")

    def test_handoff_has_only_public_fields_and_fresh_outstanding_tasks(self):
        self.post(type="progress", task=1, text="Private note /home/alice/page")
        self.start()
        self.cli("handoff", "ask", 1, "--gen", 1, "--decision", 1, thread="private-thread")
        saved = self.cli("handoff", "save", "--next", "verify")["saved"]
        self.assertEqual(saved["outstanding"][0]["attempts"][0]["base"], self.base)
        self.assertEqual(len(saved["decisions"]), 1)
        self.assertNotIn("private", json.dumps(saved).lower())
        self.assertNotIn("/home", json.dumps(saved))
        self.post(type="task", text="A new task")
        current = self.cli("handoff", "show")
        self.assertEqual(len(current["saved"]["outstanding"]), 1)
        self.assertEqual(len(current["current"]["outstanding"]), 2)
        self.assertEqual(current["current"]["next"], "verify")

    def test_recheck_planner_at_claim_and_keep_dependencies_in_handoff(self):
        def blockers(state, k):
            if k["id"] == 1 and state["tasks"][2]["state"] != "done":
                return [{"task": 2, "why": "Waiting for the interface."}]
            return []
        self.post(type="task", text="Define the interface")
        self.post(type="update", task=1, set={"needs": [2]})

        def check(state, e):
            if e["type"] == "claim" and (state.get("freeze") or blockers(state, state["tasks"][e["task"]])):
                return "Check dependencies and freeze."

        with mock.patch.object(attempts.sbteamplan, "blockers", blockers, create=True), \
                mock.patch.object(attempts.sbteamplan, "check", check):
            with self.assertRaisesRegex(ValueError, "dependencies"):
                self.start()
            self.assertEqual(self.cli("handoff", "save")["saved"]["outstanding"][0]["needs"], [2])
            self.post(type="done", task=2)
            self.start()
            state = self.state()
            state["freeze"] = {"mode": "freeze"}
            start = self.event("start", stage="test", launch="tests", base=self.base, out="test", gen=1)
            self.assertTrue(attempts.check(state, start))
            self.assertFalse(attempts.check(state, self.event("renew", gen=1)))

    def test_untrusted_board_and_arguments(self):
        for branch in ("--help", "/home/ada/page", "a/../b", "topic/.git", "topic//x", "x.lock", "a; echo"):
            with self.assertRaises(ValueError):
                self.start(out=branch)
        self.cli("attempt", "start", 1, "--launch", "private-thread", "--base", self.base,
                 thread="private-thread", ok=False)
        self.start()
        valid = self.event("start", gen=1, base=self.base, launch="other", stage="test", out="tests", id=3, ts=1)
        malformed = [dict(valid, **{key: value}) for key in
                     ("id", "ts", "task", "role", "stage", "gen", "out", "by", "as", "launch", "ttl", "worker",
                      "base", "op", "commit", "inputs") for value in ([], None, True)]
        malformed.extend([dict(valid, type="handoff", op="save", next={}),
                          dict(valid, op="takeover", stage="build", gen=10),
                          dict(valid, type="handoff", op="ask", decision=1, role=[]),
                          dict(valid, type="release", stage="build"),
                          dict(valid, type="done", stage="build"),
                          dict(valid, type="attempt", op="publish", stage="build", gen=3, commit=self.base)])
        for e in malformed:
            state = team.fold([*team.read_events(self.folder)[0], e])
            k = state["tasks"][1]
            self.assertEqual(len(k["attempts"]), 1, e)
            self.assertEqual(k["state"], "claimed", e)
            self.assertEqual(attempts.published(k), "")
        with self.board.open("ab") as f:
            f.write(b"[" * 2000 + b"]" * 2000 + b"\n" + b'{"id":3')
        self.post(**self.event("renew", gen=1))
        self.assertEqual(attempts.current(self.task())["event"], 3)

    def test_missing_or_moved_branch_and_repository_link(self):
        self.start(out="page")
        first = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", first)
        self.push("page", "unrelated")
        self.assertEqual(self.cli("recover")["rows"][0]["status"], "uncertain")
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "again", ok=False)
        original = self.repo.rename(self.repo.with_suffix(".other"))
        self.repo.symlink_to(original)
        self.assertEqual(self.cli("recover")["rows"][0]["status"], "uncertain")
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "again", ok=False)

    def test_review_restart_then_changed_candidate_requires_fresh_inputs(self):
        self.start(worker="bob")
        self.start("test", worker="ada", stage="test")
        build, test = self.push("page"), self.push("tests", "tests")
        self.post(**self.event("publish", gen=1, commit=build, by="bob"))
        self.post(**self.event("publish", gen=1, stage="test", commit=test, by="ada"))
        self.start("review", stage="review")
        self.start("integration", stage="integrate")
        observation = attempts.current(self.task(), "review")["inputs"]
        self.assertEqual(observation, {"build": build, "test": test})
        self.cli("handoff", "save")
        self.assertEqual(self.cli("attempt", "show", 1, "--stage", "review")["attempt"]["inputs"], observation)
        self.assertEqual(self.start("first", worker="bob")["gen"], 1)
        self.assertEqual(len(self.task()["attempts"]), 4)
        self.post(**self.event("fail", by="bob", gen=1, commit=build))
        self.post(**self.event("takeover", gen=1, launch="replace", worker="bob"))
        second = self.push("revised", "revision")
        self.post(**self.event("publish", gen=2, commit=second, by="bob"))
        for stage in ("review", "integrate"):
            with self.assertRaisesRegex(ValueError, "late commit"):
                self.post(**self.event("publish", stage=stage, gen=1, commit=second))
            row, = [r for r in self.cli("recover")["rows"] if r["stage"] == stage]
            self.assertIn("inputs changed", row["next"])
        self.post(**self.event("takeover", gen=1, launch="fresh", stage="review", child="failed"))
        self.assertEqual(attempts.current(self.task(), "review")["inputs"], {"build": second, "test": test})

    @unittest.skipUnless("review" in team.TYPES, "Needs the independent review module")
    def test_restart_between_real_review_steps_old_completion_and_pending_reply(self):
        plan_fold = team.sbteamplan.fold

        def criteria(state, event):
            plan_fold(state, event)
            if event["type"] == "task":
                state["tasks"][event["id"]].setdefault("plan", {})["accept"] = ["Show the page."]

        patch = mock.patch.object(team.sbteamplan, "fold", criteria)
        patch.start()
        self.addCleanup(patch.stop)
        self.cli("review", "want", 1)
        self.cli("review", "spec", 1, "--base", self.base)
        self.start(worker="bob")
        self.post(**self.event("fail", by="bob", gen=1))
        self.post(**self.event("takeover", gen=1, launch="replacement", worker="bob/page"))
        self.start("tests", stage="test", worker="ada")
        build, test = self.push("page"), self.push("tests", "tests")
        self.post(**self.event("publish", gen=2, commit=build, by="bob", **{"as": "page"}))
        self.post(**self.event("publish", gen=1, commit=test, by="ada", stage="test"))
        self.git("update-ref", "refs/heads/main", build)
        for op in (("finish", 1), ("cancel", 1, "--reason", "No change needed.")):
            error = self.cli("attempt", *op, "--gen", 2, ok=False)["error"]
            self.assertIn("review", error)
        self.start("review", stage="review", worker="alice/review")
        command = ("review", "status", 1)
        revision = self.cli(*command)["revision"]
        self.cli("review", "observe", 1, "--revision", revision, "The page opens.", label="review")
        key = (1, "--gen", 2, "--decision", 19)
        self.cli("handoff", "ask", *key, user="bob", label="page")
        self.cli("handoff", "reply", *key, "--answer", "approved")
        self.cli("handoff", "save")
        late = self.commit("late", self.base)
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.post(type="done", by="bob", task=1, gen=1, commit=late)
        self.assertEqual(self.cli(*command)["revision"], revision)
        self.assertIn("compare", self.cli(*command)["next"].lower())
        self.cli("review", "compare", 1, "--revision", revision, "passed", "The checks passed.", label="review")
        self.assertEqual(len(self.task()["attempts"]), 4)
        self.assertEqual(self.task()["attempts"][0]["late"], [late])
        self.post(**self.event("fail", by="bob", gen=2, commit=build, **{"as": "page"}))
        self.post(**self.event("takeover", gen=2, launch="correction", worker="bob/new"))
        self.cli("handoff", "receive", *key, user="bob", label="new", ok=False)
        self.cli("handoff", "receive", *key, user="bob", label="page")
        self.assertEqual(self.cli("handoff", "receive", *key, user="bob", label="page")["answer"], "approved")
        changed = self.push("correction", "correction")
        self.post(**self.event("publish", gen=3, commit=changed, by="bob", **{"as": "new"}))
        self.assertNotEqual(self.cli(*command)["revision"], revision)
        self.assertNotIn("compare", self.cli(*command)["next"].lower())
        self.cli("review", "compare", 1, "--revision", revision, "passed", "Old checks.", label="review", ok=False)
        self.assertEqual(attempts.published(self.task(), "test"), test)
        self.assertEqual(attempts.published(self.task()), changed)
        self.post(**self.event("takeover", stage="review", gen=1, child="failed", launch="review-again",
                               worker="alice/fresh"))
        revision = self.cli(*command)["revision"]
        for op, args in (("observe", ["The revised page opens."]), ("compare", ["passed", "The checks passed."]),
                         ("verdict", ["passed", "The page meets the criteria."])):
            self.cli("review", op, 1, "--revision", revision, *args, label="fresh")
        self.git("update-ref", "refs/heads/main", changed)
        for _ in range(2):
            self.post(**self.event("accept", gen=3, commit=changed))
        self.assertEqual(sum(a["state"] == "accepted" for a in self.task()["attempts"]), 1)
        self.cli("attempt", "finish", 1, "--gen", 3)
        self.assertEqual(self.task()["state"], "done")

    @unittest.skipUnless("update" in team.TYPES, "Needs the team planner")
    def test_real_dependency_cycle_and_concurrent_stage_gate(self):
        dependency = self.post(type="task", text="Define the interface")["id"]
        self.post(type="update", task=1, set={"needs": [dependency]})
        with self.assertRaises(ValueError):
            self.post(type="update", task=dependency, set={"needs": [1]})
        for stage in ("build", "test"):
            with self.assertRaises(ValueError):
                self.start(stage, stage=stage)
        self.assertEqual(self.cli("handoff", "save")["saved"]["outstanding"][0]["needs"], [dependency])
        self.post(type="done", task=dependency)
        self.start("build")
        self.start("test", stage="test", worker="bob")

    def test_team_link_or_inbox_is_not_a_decision_handoff(self):
        import sbconnect
        sessions = [{"sessionId": "s1", "client": {"label": sbconnect.team_label("bob")}},
                    {"sessionId": "s2", "client": {"label": sbconnect.team_label("ada")}, "revokedAt": "later"}]
        self.assertEqual([g["to"] for g in sbconnect.team_grants(sessions)], ["bob"])
        self.start(worker="alice/page")
        key = [1, "--gen", 1, "--decision", 42]
        self.cli("handoff", "ask", *key, label="page", thread="original")
        self.cli("handoff", "reply", *key, "--answer", "pause", user="bob")
        Path(team.inbox_path("alpha")).write_text(json.dumps({"threads": {"": "other", "page": "replacement"}}))
        for user in ("alice", "bob", "ada"):
            self.cli("handoff", "receive", *key, user=user, label="page", thread="replacement", ok=False)
        self.assertEqual(self.cli("handoff", "receive", *key, label="page", thread="original")["answer"], "pause")

    def test_tip_beats_an_earlier_checkpoint(self):
        for i, op in enumerate(("renew", "fail", "renew"), 1):
            task = self.post(type="task", text="Another build")["id"]
            out = f"work/{i}"
            self.start(f"job-{i}", task=task, out=out)
            partial = self.push(out, f"partial-{i}")
            self.post(**self.event(op, gen=1, task=task, commit=partial))
            tip = self.commit("finished", partial)
            self.git("update-ref", "refs/heads/" + out, tip)
            row = next(r for r in self.cli("recover")["rows"] if r["task"] == task)
            self.assertEqual(row["commit"], tip)
            if i == 3:
                self.cli("attempt", "takeover", task, "--gen", 1, "--launch", "retry")
            else:
                self.cli("attempt", "publish", task, "--gen", 1, "--commit", tip)
            self.assertEqual(attempts.published(self.state()["tasks"][task]), tip)

    def test_different_result_after_publication_remains_visible(self):
        self.start(out="result")
        original = self.push("result")
        self.post(**self.event("publish", gen=1, commit=original))
        other = self.push("other", "different")
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.post(**self.event("publish", gen=1, commit=other))
        self.assertEqual(attempts.current(self.task())["late"], [other])
        self.assertEqual(attempts.published(self.task()), original)
        self.assertIn(other, json.dumps(self.cli("recover")["late"]))

    def test_bad_ids_cannot_erase_tasks_or_change_the_next_id(self):
        self.start()
        with self.board.open("a") as f:
            for bad in (str(2**63), "9" * 4300, "true", "-2", "1.5", "0", "1"):
                f.write('{"type":"task","id":' + bad + ',"text":"duplicate"}\n')
            f.write('{"id":12,"type":"msg"}\n{"id":8,"type":"task"}\n')
        self.assertEqual([e["id"] for e in team.read_events(self.folder)[0]], [1, 2, 12])
        self.assertEqual(self.post(type="task", text="Next", id=1)["id"], 13)
        with self.assertRaises(ValueError):
            self.start("second", worker="bob")
        self.assertEqual(attempts.current(self.task())["gen"], 1)
        events = team.read_events(self.folder)[0]
        folded = team.fold([events[1], events[0], dict(events[0], text="other")])
        self.assertEqual(folded["tasks"][1]["title"], "Build a page")
        self.assertEqual(attempts.current(folded["tasks"][1])["gen"], 1)
        with self.board.open("a") as f:
            for n in (2**53 - 1, 2**53, 14):
                f.write(json.dumps(dict(id=n, type="msg")) + "\n")
        self.assertEqual([e["id"] for e in team.read_events(self.folder, 13)[0]], [14])
        self.assertFalse(team.read_events(self.folder, 2**53 - 2)[0])
        self.assertEqual(self.post(type="msg")["id"], 15)
        self.assertEqual(self.post(type="task")["id"], 16)

    def test_reply_between_read_and_receipt_and_interrupted_print(self):
        self.start()
        key = (1, "--gen", 1, "--decision", 7)
        self.cli("handoff", "ask", *key)
        append = team.Context.append

        def between(ctx, e):
            self.post(type="handoff", task=1, op="reply", stage="build", gen=1, decision=7, by="bob", answer="pause")
            return append(ctx, e)

        with mock.patch.object(team.Context, "append", between):
            first = self.cli("handoff", "receive", *key)
        before = self.board.read_bytes()
        self.assertEqual(first["answer"], "pause")
        self.assertEqual(first["answered_by"], "bob")
        self.assertEqual(first, self.cli("handoff", "receive", *key))
        self.cli("handoff", "receive", *key, user="bob", ok=False)
        self.assertEqual(before, self.board.read_bytes())

    def test_no_existing_ref_and_no_base_as_build_output(self):
        self.push("team/1/build/1")
        for out in ("main", "team/1/build/1"):
            with self.assertRaises(ValueError):
                self.start(out=out)
        self.start(out="result")
        self.git("update-ref", "refs/heads/result", self.base)
        self.assertNotEqual(self.cli("recover")["rows"][0]["status"], "verify")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", self.base, ok=False)
        retry = ("attempt", "takeover", 1, "--gen", 1, "--launch", "retry", "--child", "not-started")
        self.cli(*retry, "--out", "main", ok=False)
        self.assertEqual(self.cli(*retry)["attempt"]["gen"], 2)
        self.assertFalse(attempts.published(self.task()))

    def test_authorized_takeover_clears_block_and_allows_new_thread(self):
        self.start(worker="bob/old")
        self.post(type="blocked", task=1, by="ada", text="Waiting")
        self.post(**self.event("fail", gen=1, by="bob", **{"as": "old"}))
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "retry", label="restart")
        self.assertEqual(self.task()["state"], "claimed")
        self.assertNotIn("note", self.task())

    def test_owner_creator_and_explicit_coordinator_can_recover(self):
        self.start(worker="bob/old")
        self.post(type="blocked", task=1, by="ada")
        self.cli("handoff", "unblock", 1, user="ada", ok=False)
        self.cli("handoff", "unblock", 1, user="bob", label="new")
        self.assertEqual(self.task()["owner"], "bob/old")
        self.assertEqual(self.task()["state"], "claimed")
        self.cli("handoff", "transfer", 1, "--recipient", "ada", user="ada", ok=False)
        self.cli("handoff", "transfer", 1, "--recipient", "ada", label="new")
        self.post(type="blocked", task=1, by="bob")
        self.cli("handoff", "unblock", 1, user="ada", label="other")
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "new", "--child", "failed", user="ada")
        self.assertEqual(self.task()["coordinator"], "ada")

    def test_replay_identifies_request_and_flags_repeat(self):
        args = ("attempt", "start", 1, "--launch", "same", "--base", self.base, "--worker", "bob")
        self.assertFalse(self.cli(*args)["replayed"])
        self.assertTrue(self.cli(*args, label="restart")["replayed"])
        self.cli(*args, user="ada", ok=False)
        self.cli(*args, "--worker", "ada", ok=False)
        self.cli(*args, "--base", "a"*40, ok=False)
        self.assertEqual(team.last_id(self.folder), 2)

    def test_outdated_published_and_accepted_reviews_can_be_replaced(self):
        self.start()
        build = self.push("page")
        self.post(**self.event("publish", gen=1, commit=build))
        for i in (1, 2):
            if i == 1:
                self.start("first-review", stage="review")
            review = self.push(f"checked-{i}", f"review-{i}")
            self.post(**self.event("publish", gen=i, stage="review", commit=review))
            if i == 2:
                self.post(**self.event("accept", gen=i, stage="review", commit=review))
            self.post(**self.event("fail", gen=i, commit=build))
            self.post(**self.event("takeover", gen=i, launch=f"rebuild-{i}"))
            build = self.push(f"page-{i}", f"candidate-{i}")
            self.post(**self.event("publish", gen=i + 1, commit=build))
            self.post(**self.event("takeover", stage="review", gen=i, launch=f"review-{i}"))
            self.assertEqual(attempts.current(self.task(), "review")["gen"], i + 1)

    def test_interrupted_route_write_does_not_reserve_decision(self):
        self.start()
        args = ("handoff", "ask", 1, "--gen", 1, "--decision", 1)
        with mock.patch.object(json, "dump", side_effect=OSError):
            self.cli(*args, thread="first", ok=False)
        self.cli(*args, thread="second")
        self.cli(*args, thread="first", ok=False)

    def test_same_account_can_answer_another_participants_decision(self):
        self.start(worker="alice/page")
        key = (1, "--gen", 1, "--decision", 3)
        self.cli("handoff", "ask", *key, label="page")
        reply = ("handoff", "reply", *key, "--answer", "approved")
        self.cli(*reply, label="page", ok=False)
        self.cli(*reply, label="lead")
        receipt = self.cli("handoff", "receive", *key, label="page")
        self.assertEqual(receipt["answered_by"], "alice/lead")

    def test_no_self_approval_even_after_redirect(self):
        self.start()
        key = (1, "--gen", 1, "--decision", 3)
        self.cli("handoff", "ask", *key)
        reply = ("handoff", "reply", *key, "--answer", "approved")
        self.cli(*reply, ok=False)
        self.cli("handoff", "redirect", *key, "--recipient", "bob/review")
        self.cli(*reply, ok=False)
        self.cli(*reply, user="bob", label="review", ok=False)
        self.cli(*reply, user="ada", label="lead")
        receipt = self.cli("handoff", "receive", *key, user="bob", label="review")
        self.assertEqual(receipt["answered_by"], "ada/lead")

    def test_recovery_lists_superseded_branch_and_late_report(self):
        self.start(out="old")
        self.post(**self.event("takeover", gen=1, launch="retry", child="failed"))
        pushed = self.push("old")
        other = self.commit("different", self.base)
        with self.assertRaises(ValueError):
            self.post(**self.event("publish", gen=1, commit=other))
        before = self.board.read_bytes()
        report = self.cli("recover")
        self.assertEqual({r["commit"] for r in report["late"]}, {pushed, other})
        self.assertEqual(report["rows"][0]["gen"], 2)
        self.assertEqual(self.board.read_bytes(), before)

    def test_compact_saves_and_linear_replay(self):
        with self.board.open("a") as f:
            for i in range(2, 10000):
                event = dict(id=i, ts=i, by="bob", type="task" if i <= 1500 else "handoff", op="save", next="wait")
                f.write(json.dumps(event) + "\n")
        with mock.patch.object(attempts, "_snapshot", side_effect=AssertionError("Rebuilt a historical save")):
            self.assertEqual(len(self.state()["handoffs"]), 1)
        saved = self.post(type="handoff", op="save", next="check")
        self.assertNotIn("outstanding", saved)
        self.assertLess(len(json.dumps(saved)), 200)
        self.assertEqual(len(self.cli("handoff", "show")["saved"]["outstanding"]), 1500)

    def test_coordinator_can_reject_verified_commit_without_child_failure(self):
        self.start(worker="bob")
        commit = self.push("built")
        self.post(**self.event("publish", gen=1, commit=commit, by="bob"))
        self.cli("attempt", "fail", 1, "--gen", 1, "--commit", commit)
        self.assertEqual(attempts.current(self.task())["state"], "failed")

    def test_old_clients_conflict_and_malformed_board_display(self):
        self.start(worker="bob")
        self.post(type="task", text=[])
        self.post(type="decision", text=["bad"])
        self.post(type="msg", text={"bad": 1})
        self.assertIn("Build a page", team.board_text("alpha", self.folder))
        for op in ("claim", "done"):
            team.append(self.folder, dict(type=op, task=1, by="ada", text="branch page"), check=False)
        conflicts = self.cli("recover")["conflicts"]
        self.assertEqual([e["type"] for e in conflicts], ["claim", "done"])
        self.assertEqual(conflicts[-1]["text"], "branch page")
        self.assertEqual(self.task()["owner"], "bob")

    def test_unborn_default_branch_is_reserved_and_worker_account_can_renew(self):
        self.git("symbolic-ref", "HEAD", "refs/heads/future")
        with self.assertRaises(ValueError):
            self.start(out="future")
        self.start(worker="bob/page")
        self.cli("attempt", "renew", 1, "--gen", 1, user="bob", label="restarted")
        self.cli("attempt", "renew", 1, "--gen", 1, user="ada", label="page", ok=False)
        self.assertEqual(attempts.current(self.task())["who"], "bob/page")

    def test_old_empty_route_can_be_retried_without_replacing_a_valid_one(self):
        self.start()
        ctx = team.Context("alpha", self.folder, "alice", "", {}, None)
        path = Path(attempts._route(ctx, dict(task=1, stage="build", gen=1, decision=3)))
        path.touch()
        args = ("handoff", "ask", 1, "--gen", 1, "--decision", 3)
        self.cli(*args, thread="original")
        self.cli(*args, thread="other", ok=False)
        self.assertEqual(path.read_bytes(), b"")

    def test_publish_names_actual_branch_tip_and_how_to_fix_a_missing_push(self):
        self.start(out="page")
        tip = self.push("page")
        local = self.commit("not pushed", tip)
        for _ in range(2):
            error = self.cli("attempt", "publish", 1, "--gen", 1, "--commit", local, ok=False)["error"]
            for word in ("page", tip, "push", "publish"):
                self.assertIn(word, error.lower())
        self.assertEqual(attempts.current(self.task())["late"], [local])
        self.git("update-ref", "refs/heads/page", local)
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", local)
        self.assertEqual(attempts.published(self.task()), local)
        self.assertEqual(self.cli("recover")["late"], [])

    def test_newer_work_does_not_hide_the_published_commit(self):
        self.start(out="page")
        tip = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", tip)
        newer = self.commit("more work", tip)
        self.git("update-ref", "refs/heads/page", newer)
        report = self.cli("recover")
        row = report["rows"][0]
        self.assertEqual((row["status"], row["commit"]), ("verify", tip))
        self.assertIn("newer", row["next"].lower())
        self.assertEqual(report["late"][0]["commit"], newer)
        result = self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "retry")
        self.assertEqual(result["attempt"]["commit"], tip)
        self.assertEqual(result["attempt"]["gen"], 1)

    def test_finish_requires_current_generation_authority_and_actual_target(self):
        child = self.post(type="task", text="Next step", needs=[1])["id"]
        self.start(out="page", worker="bob/page")
        finish = ("attempt", "finish", 1, "--gen", 1)
        self.cli(*finish, ok=False)
        build = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", build)
        self.cli(*finish, ok=False)
        self.cli(*finish, "--target", "page", ok=False)
        self.cli(*finish, "--target", "main~1", ok=False)
        tip = self.commit("another change", build)
        self.git("update-ref", "refs/heads/main", tip)
        self.cli(*finish, user="ada", ok=False)
        self.cli(*finish, "--commit", tip, ok=False)
        self.cli("attempt", "finish", 1, "--gen", 2, ok=False)
        self.cli("attempt", "finish", 1, ok=False)
        self.cli("attempt", "start", child, "--launch", "next", "--base", tip, ok=False)
        self.cli(*finish, user="bob", label="lead")
        self.assertEqual(self.task()["state"], "done")
        self.assertEqual(self.task()["accepted"], tip)
        self.assertEqual(attempts.current(self.task())["state"], "accepted")
        self.assertEqual(self.cli("recover")["rows"], [])
        self.cli("attempt", "start", child, "--launch", "next", "--base", tip)

    def test_finish_on_project_origin_uses_remote_branch_and_keeps_paths_private(self):
        self.start(out="page")
        build = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", build)
        remote = self.folder / "project.git"
        checkout = self.folder / "checkout"
        self.git("clone", "--bare", str(self.repo), str(remote))
        self.git("clone", str(remote), str(checkout))
        self.git("-C", str(checkout), "branch", "release", build)
        finish = ("attempt", "finish", 1, "--gen", 1, "--repo", checkout, "--target", "release")
        self.cli(*finish, ok=False)
        self.git("-C", str(remote), "update-ref", "refs/heads/release", build)
        self.cli(*finish)
        self.assertEqual(self.task()["accepted"], build)
        self.assertIn("release", self.task()["result"])
        self.assertNotIn(str(self.folder), self.board.read_text())

    def test_cancel_requires_reason_and_current_generation_then_frees_dependents(self):
        child = self.post(type="task", text="Next step", needs=[1])["id"]
        self.start(out="page", worker="bob")
        self.cli("attempt", "fail", 1, "--gen", 1, user="bob")
        self.cli("attempt", "takeover", 1, "--gen", 1, "--launch", "new", "--worker", "bob")
        cancel = ("attempt", "cancel", 1, "--gen")
        reason = ("--reason", "Already covered by another change.")
        self.cli(*cancel, 1, *reason, ok=False)
        self.cli(*cancel, 2, ok=False)
        self.cli(*cancel, 2, "--reason", " ", ok=False)
        self.cli(*cancel, 2, "--reason", "See /home/alice/page", ok=False)
        self.cli(*cancel, 2, "--reason", "See private-thread", thread="private-thread", ok=False)
        self.cli(*cancel, 2, *reason, user="ada", ok=False)
        self.cli("handoff", "transfer", 1, "--recipient", "ada")
        self.cli(*cancel, 2, *reason, user="ada", label="lead")
        self.assertEqual(self.task()["state"], "done")
        self.assertNotIn("accepted", self.task())
        self.assertIn(reason[1], self.task()["result"])
        self.assertEqual(self.cli("recover")["rows"], [])
        self.cli("attempt", "start", child, "--launch", "next", "--base", self.base)

    def test_finish_racing_cancel_has_one_replayable_outcome(self):
        self.start(out="page")
        build = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", build)
        self.git("update-ref", "refs/heads/main", build)
        close = dict(type="done", by="alice", task=1, gen=1, stage="build")
        finish = dict(close, resolution="finished")
        cancel = dict(close, resolution="cancelled", reason="No change needed.")
        winner, = self.race(finish, cancel)
        before = self.board.read_bytes()
        self.assertEqual(self.post(**(finish if winner["resolution"] == "finished" else cancel)), winner)
        self.assertEqual(self.board.read_bytes(), before)
        self.assertEqual(self.task()["state"], "done")
        self.assertEqual(self.task().get("accepted"), build if winner["resolution"] == "finished" else None)

    def test_explicit_completion_respects_queue_and_required_review(self):
        self.start(out="page")
        build = self.push("page")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", build)
        self.git("update-ref", "refs/heads/main", build)
        self.post(type="merge", op="submit", task=1, repo="team", target="main", commit=build)
        for op in (("finish", 1), ("cancel", 1, "--reason", "No change needed.")):
            error = self.cli("attempt", *op, "--gen", 1, ok=False)["error"]
            self.assertIn("queue", error)
        team.append(self.folder, dict(type="done", task=1, gen=1, stage="build", by="alice", resolution="finished",
                                      commit=build, target="main", tip=build), check=False)
        self.assertNotEqual(self.task()["state"], "done")
        self.post(type="merge", op="withdraw", task=1)
        self.cli("attempt", "finish", 1, "--gen", 1)
        self.assertEqual(self.task()["state"], "done")

    def test_checkpoint_disagreement_does_not_hide_either_commit(self):
        self.start(out="page")
        tip = self.push("page")
        other = self.push("different", "another result")
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", other, ok=False)
        report = self.cli("recover")
        self.assertEqual(report["late"][0]["commit"], other)
        self.assertEqual(report["rows"][0]["commit"], tip)
        self.cli("attempt", "publish", 1, "--gen", 1, "--commit", tip)
        self.assertEqual(attempts.published(self.task()), tip)
