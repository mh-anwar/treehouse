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

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, "-c", "user.name=Alice", "-c", "user.email=alice@example.net",
                               *args], check=True, capture_output=True, input="", text=True).stdout.strip()

    def commit(self, message, parent=None):
        return self.git("commit-tree", self.tree, "-m", message, *(["-p", parent] if parent else []))

    def push(self, branch, message="build"):
        commit = self.commit(message, self.base)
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
        self.assertEqual(self.start(winner["launch"]), winner)
        self.assertEqual(self.post(**self.event("takeover", gen=1, launch=replacement["launch"])), replacement)
        self.assertEqual(self.board.read_bytes(), before)

    def test_simultaneous_identical_launch(self):
        request = self.event("start", base=self.base, launch="same")
        first, duplicate = self.race(request, request)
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
        self.cli("handoff", "receive", *key, ok=False, **who)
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
        self.cli("handoff", "reply", *key, "--answer", "revise")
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
        self.assertEqual(self.start("first")["gen"], 1)
        self.assertEqual(len(self.task()["attempts"]), 4)
        self.post(**self.event("fail", by="bob", gen=1, commit=build))
        self.post(**self.event("takeover", gen=1, launch="replace", worker="bob"))
        second = self.push("revised", "revision")
        self.post(**self.event("publish", gen=2, commit=second, by="bob"))
        for stage in ("review", "integrate"):
            with self.assertRaisesRegex(ValueError, "input revisions"):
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
        self.cli("handoff", "receive", *key, user="bob", label="page", ok=False)
        changed = self.push("correction", "correction")
        self.post(**self.event("publish", gen=3, commit=changed, by="bob", **{"as": "new"}))
        self.assertNotEqual(self.cli(*command)["revision"], revision)
        self.assertNotIn("compare", self.cli(*command)["next"].lower())
        self.cli("review", "compare", 1, "--revision", revision, "passed", "Old checks.", label="review", ok=False)
        self.assertEqual(attempts.published(self.task(), "test"), test)
        self.assertEqual(attempts.published(self.task()), changed)
        self.post(**self.event("takeover", stage="review", gen=1, child="failed", launch="review-again",
                               worker="alice/review"))
        revision = self.cli(*command)["revision"]
        for op, args in (("observe", ["The revised page opens."]), ("compare", ["passed", "The checks passed."]),
                         ("verdict", ["passed", "The page meets the criteria."])):
            self.cli("review", op, 1, "--revision", revision, *args, label="review")
        self.git("update-ref", "refs/heads/main", changed)
        for _ in range(2):
            self.post(**self.event("accept", gen=3, commit=changed))
        self.assertEqual(sum(a["state"] == "accepted" for a in self.task()["attempts"]), 1)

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
