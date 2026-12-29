"""Review against real Git commits and a temporary board, with stand-ins for plan and attempts."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbteam  # noqa: E402
import sbteamattempt  # noqa: E402
import sbteamreview as review  # noqa: E402


CRITERIA = ["Only positive numbers qualify."]
BASE, BUILD, TEST = "a" * 40, "b" * 40, "c" * 40


class Stages:
    @staticmethod
    def fold(state, ev):
        if ev["type"] == "task":
            state["tasks"][ev["id"]]["plan"] = {"accept": ev.get("accept", [])}
        elif ev["type"] == "update":
            state["tasks"][ev["task"]]["plan"].update(ev["set"])
        elif ev["type"] == "attempt":
            state["tasks"][ev["task"]].setdefault("attempts", []).append(ev)

    @staticmethod
    def current(k, stage):
        return next((a for a in reversed(k.get("attempts", [])) if a["stage"] == stage), None)

    @staticmethod
    def published(k, stage):
        a = Stages.current(k, stage)
        return a["commit"] if a and a["state"] in ("published", "accepted") else ""

    @staticmethod
    def check(state, ev):
        pass

    @staticmethod
    def arguments(sub, commands):
        pass

    @staticmethod
    def run(a, ctx):
        pass


class Board(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, SHAREDBOX_TEAMS=tmp, HOME=tmp, BOX_TEAM="alpha"))
        self.enterContext(mock.patch.object(sbteam, "me", return_value="alice"))
        self.enterContext(mock.patch.object(sbteam, "PARTS", (Stages, review)))
        self.enterContext(mock.patch.object(sbteam, "TYPES", (*sbteam.TYPES, "attempt", "update")))
        for f in ("prepare", "expire", "check"):
            self.enterContext(mock.patch.object(sbteamattempt, f, return_value=None, create=True))
        for f in ("current", "published"):
            self.enterContext(mock.patch.object(sbteamattempt, f, getattr(Stages, f), create=True))
        self.team = Path(tmp) / "alpha"
        self.team.mkdir()
        self.post(type="task", by="ada", text="Private intent in title", accept=CRITERIA)

    def post(self, **ev):
        if ev["type"] != "task":
            ev["task"] = 1
        return sbteam.append(self.team, ev)

    def task(self):
        return sbteam.fold(sbteam.read_events(self.team)[0])["tasks"][1]

    def cli(self, op, *args, label="reader", revision=None, error=None):
        argv = ["--as", label, "review", op]
        if op == "prompt":
            argv.append(args[0])
            args = args[1:]
        argv.extend(["1", *args, "--json"])
        if op in ("observe", "compare", "verdict", "fault"):
            argv.extend(["--revision", revision or self.status()["revision"]])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = sbteam.main(argv, {})
        result = json.loads(out.getvalue())
        self.assertEqual(code, int(error is not None), result)
        if error:
            self.assertIn(error, result["error"])
        return result

    def status(self):
        return self.cli("status")

    def start(self, base=BASE):
        self.cli("want")
        self.cli("spec", "--base", base)

    def publish(self, stage, commit, base=BASE, who=None, state="published"):
        prev = Stages.current(self.task(), stage)
        return self.post(type="attempt", stage=stage, commit=commit, gen=prev["gen"] + 1 if prev else 1,
                         base=base, who=who or "alice/" + stage, state=state)

    def ready(self):
        self.start()
        self.publish("build", BUILD)
        self.publish("test", TEST)

    def observe(self):
        return self.cli("observe", "Zero qualifies.")

    def compare(self, result="passed"):
        with mock.patch.object(review, "_diff", return_value="patch"):
            self.cli("compare", result, "Checked zero.")

    def passed(self):
        self.observe()
        self.compare()
        self.cli("verdict", "passed", "All criteria met.")


class ReviewTest(Board):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(review, "_diff", return_value="patch"))

    def test_short_path_and_waiting_for_both(self):
        self.assertFalse(review.needed(self.task()))
        self.assertEqual(review.verdict(self.task(), BUILD), "not-needed")
        self.assertFalse(self.status()["needed"])
        self.start()
        self.assertTrue(self.cli("want")["repeated"])
        self.assertTrue(self.cli("spec", "--base", BASE)["repeated"])
        self.publish("build", BUILD)
        self.publish("test", TEST, state="running")
        self.cli("observe", "No.", error="Waiting for the test")
        self.assertEqual(review.verdict(self.task(), BUILD, TEST), "waiting")
        self.publish("test", TEST, base="e" * 40)
        self.cli("observe", "No.", error="same base")
        self.publish("test", BUILD)
        self.cli("observe", "No.", error="separately")
        self.publish("test", TEST, who="alice/build")
        self.cli("observe", "No.", error="different agents")

    def test_replay_preserves_observation_and_reviewer(self):
        self.ready()
        self.cli("compare", "passed", "Fine.", error="observation")
        self.cli("verdict", "passed", "Fine.", error="observation")
        for author in ("build", "test"):
            self.cli("observe", "Fine.", label=author, error="neither")
            self.cli("prompt", "reviewer", label=author, error="neither")
        self.publish("review", "", state="running", who="alice/reader")
        self.cli("observe", "Fine.", label="other", error="current review")
        original = self.observe()
        self.assertEqual(self.observe()["event"], original["event"])
        self.assertEqual(sbteam.last_id(self.team), original["event"]["id"])
        self.cli("observe", "Changed.", error="cannot be changed")
        self.cli("verdict", "passed", "Fine.", error="Compare")
        self.compare("failed")
        self.cli("verdict", "passed", "Fine.", error="failed check")
        self.cli("verdict", "failed", "Incorrect.", error="--fault")
        result = self.cli("verdict", "failed", "Incorrect.", "--fault", "implementation")
        self.assertEqual(result["event"]["to"], "alice/build")
        self.assertTrue(sbteam.relevant(result["event"], "alice", "build"))
        self.assertFalse(sbteam.relevant(result["event"], "alice", "test"))
        self.assertEqual(review.verdict(self.task(), BUILD, TEST), "failed")
        self.assertTrue(self.cli("verdict", "failed", "Incorrect.", "--fault", "implementation")["repeated"])
        self.assertEqual(self.status()["extra_attempts"], 2)

    def test_new_diff_between_steps_or_after_pass(self):
        self.ready()
        old = self.status()["revision"]
        self.observe()
        self.publish("build", "d" * 40)
        self.cli("compare", "passed", "Fine.", revision=old, error="revision changed")
        self.cli("compare", "passed", "Fine.", label="second", error="observation")
        self.cli("observe", "Fresh look.", label="second")
        self.cli("compare", "passed", "Checked.", label="second")
        self.cli("verdict", "passed", "All criteria met.", label="second")
        self.assertEqual(review.verdict(self.task(), "d" * 40, TEST), "passed")
        self.assertEqual(review.verdict(self.task(), "d" * 40), "waiting")
        self.assertEqual(review.verdict(self.task(), BUILD, TEST), "waiting")
        self.publish("test", "e" * 40)
        self.assertEqual(review.verdict(self.task(), "d" * 40, TEST), "waiting")
        self.assertEqual(self.status()["verdict"], "waiting")
        self.publish("test", TEST)
        self.cli("verdict", "passed", "Fine.", label="third", error="observation")

    def test_spec_restarts_and_cannot_hide_previous_failure(self):
        self.start()
        result = self.cli("fault", "specification", "Does zero count?")
        self.assertEqual(result["event"]["to"], "alice/reader")
        self.cli("prompt", "builder", error="clarify")
        self.publish("build", BUILD)
        self.publish("test", TEST)
        self.post(type="update", set={"accept": ["Zero qualifies too."]})
        self.cli("spec", "--base", BASE, error="--why")
        self.cli("spec", "--base", BASE, "--why", "Clarified.", error="--decision")
        new = self.cli("spec", "--base", BASE, "--why", "Clarified.", "--decision")
        self.assertEqual(new["event"]["previous"], 3)
        self.cli("observe", "Fine.", error="new build")
        self.publish("build", BUILD)
        self.cli("observe", "Fine.", error="new test")
        self.publish("test", TEST)
        self.passed()
        self.post(type="update", set={"accept": CRITERIA})
        self.post(type="update", set={"accept": ["Zero qualifies too."]})
        self.assertEqual(review.verdict(self.task(), BUILD, TEST), "waiting")
        self.assertIn("Criteria changed", self.status()["next"])

    def test_pauses_and_two_failed_corrections(self):
        self.ready()
        self.cli("fault", "implementation", "Zero qualifies.")
        self.publish("test", "e" * 40)
        self.cli("fault", "implementation", "Still wrong.", error="corrected build")
        for cause in ("infrastructure", "exhausted"):
            self.cli("fault", cause, "Check later.", "--stage", "build")
            self.cli("prompt", "builder", error="paused attempt")
            self.assertIn(CRITERIA[0], self.cli("prompt", "test")["prompt"])
            self.assertEqual(self.status()["paused"], ["build"])
            self.cli("fault", "resume", "Confirmed.", "--stage", "build")
        self.assertEqual(self.status()["failed_corrections"], 0)
        for i in (1, 2):
            self.publish("build", str(i) * 40)
            failure = self.cli("fault", "implementation", "Still wrong.")
            self.assertEqual(self.status()["failed_corrections"], i)
        self.assertEqual(failure["event"]["to"], "ada")
        self.publish("build", "3" * 40)
        self.assertTrue(self.status()["needs_decision"])
        self.cli("observe", "Fine.", error="person")
        self.cli("prompt", "builder", error="person")
        self.cli("spec", "--decision", "--why", "Approved another try.", "--base", BASE)
        self.assertFalse(self.status()["needs_decision"])

    def test_board_time_and_extra_work_survive_acceptance(self):
        with mock.patch.object(sbteam.time, "time", return_value=10):
            self.ready()
            self.publish("build", "d" * 40)
            self.passed()
        with mock.patch.object(sbteam.time, "time", return_value=47.5):
            self.post(type="done")
        self.assertEqual(self.status()["seconds"], 37.5)
        self.assertEqual(self.status()["extra_attempts"], 3)

    def test_concurrent_observations_and_late_replies(self):
        self.ready()
        inputs = self.status()
        event = dict(type="review", op="observe", inputs=inputs["inputs"], revision=inputs["revision"])
        barrier = threading.Barrier(2)
        results = []

        def record(text):
            barrier.wait()
            try:
                results.append(self.post(**event, text=text))
            except ValueError:
                results.append(None)

        threads = [threading.Thread(target=record, args=(s,)) for s in ("One.", "Two.")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(bool(r) for r in results), 1)
        self.publish("test", "e" * 40)
        with self.assertRaisesRegex(ValueError, "revision changed"):
            self.post(**event, text="Too late.")

    def test_attempt_gate_and_recovery(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "Wait for"):
            self.post(type="done")
        self.publish("build", BUILD)
        attempt = dict(type="attempt", op="start", stage="test", worker="alice/build")
        with self.assertRaisesRegex(ValueError, "different agents"):
            self.post(**attempt, base=BASE)
        with self.assertRaisesRegex(ValueError, "base"):
            self.post(**attempt, base=BUILD)
        self.publish("test", TEST)
        self.observe()
        self.cli("fault", "exhausted", "Plan exhausted.", "--stage", "review")
        self.cli("compare", "passed", "Fine.", error="paused attempt")
        with self.assertRaisesRegex(ValueError, "paused attempt"):
            self.post(type="attempt", op="start", stage="review", worker="alice/reader", base=BASE)
        self.cli("fault", "resume", "Confirmed access.", "--stage", "review")
        self.compare()
        self.cli("verdict", "passed", "All checks passed.")
        self.assertEqual(self.status()["failed_corrections"], 0)
        self.assertEqual(self.status()["verdict"], "passed")

    def test_infrastructure_cannot_erase_a_failed_check(self):
        self.ready()
        original = self.observe()
        self.compare("failed")
        for label in ("reader", "build"):
            self.cli("fault", "infrastructure", "Runner unavailable.", "--stage", "review", label=label)
            self.cli("fault", "resume", "Runner restored.", "--stage", "review", label=label)
            self.assertEqual(self.observe()["event"], original["event"])
            self.cli("compare", "passed", "Looks good.", error="cannot be changed")
            self.cli("verdict", "passed", "Looks good.", error="failed check")
            self.assertEqual(self.status()["verdict"], "failed")
            self.assertEqual(self.status()["failed_corrections"], 0)

    def test_previous_workers_cannot_switch_roles(self):
        self.ready()
        self.publish("build", BUILD, who="alice/replacement")
        self.cli("observe", "Fine.", label="build", error="neither")
        for stage in ("test", "review"):
            with self.assertRaisesRegex(ValueError, "different agents"):
                self.post(type="attempt", op="takeover", stage=stage, base=BASE, worker="alice/build")
        self.publish("test", TEST, who="alice/build")
        self.cli("observe", "Fine.", error="different agents")

    def test_criteria_require_decision_even_after_outputs_are_replaced(self):
        self.ready()
        self.publish("test", "", state="running")
        self.post(type="update", set={"accept": ["Everything qualifies."]})
        self.cli("spec", "--base", BASE, "--why", "Clearer.", error="--decision")

    def test_failed_comparison_persists_across_generations(self):
        self.ready()
        self.publish("review", "", state="running", who="alice/reader")
        self.observe()
        self.compare("failed")
        with self.assertRaisesRegex(ValueError, "fresh reviewer"):
            self.post(type="attempt", op="takeover", stage="review", base=BASE, worker="alice/reader")
        self.publish("review", "", state="running", who="alice/new")
        self.publish("build", BUILD)
        self.publish("test", TEST)
        self.cli("observe", "Changed.", label="new", error="failed comparison")
        self.assertEqual(self.status()["verdict"], "failed")
        self.post(type="update", set={"accept": ["Everything qualifies."]})
        self.cli("spec", "--base", BASE, "--why", "Clearer.", error="--decision")
        self.cli("spec", "--base", BASE, "--why", "New scope.", "--decision")

    def test_observer_cannot_restart_or_move_to_another_role(self):
        self.ready()
        self.observe()
        self.publish("review", "", state="running", who="alice/reader")
        self.cli("observe", "Changed.", error="fresh reviewer")
        with self.assertRaisesRegex(ValueError, "different agents"):
            self.post(type="attempt", op="takeover", stage="test", base=BASE, worker="alice/reader")

    def test_reclassify_only_by_reporter_for_original_inputs(self):
        self.ready()
        self.observe()
        self.compare("failed")
        revision = self.status()["revision"]
        self.cli("verdict", "failed", "Wrong.", "--fault", "implementation")
        self.publish("test", "d" * 40)
        self.cli("fault", "test", "Bad test.", revision=revision, label="build", error="original reporter")
        result = self.cli("fault", "test", "Bad test.", revision=revision)
        self.assertEqual(result["event"]["to"], "alice/test")
        self.assertEqual(self.status()["failed_corrections"], 0)
        self.assertEqual(self.status()["role"], "test")
        self.assertEqual(self.task()["review"]["failures"], 1)
        with mock.patch.object(review, "_git", side_effect=lambda *args: args[-1]):
            self.cli("observe", "Fresh look.", label="second")
        self.publish("test", TEST)
        self.cli("observe", "Again.", label="third", error="corrected test")

    def test_cannot_return_to_any_rejected_build(self):
        self.ready()
        for candidate in (BUILD, "d" * 40):
            self.publish("build", candidate)
            self.cli("fault", "implementation", "Zero qualifies.")
        self.publish("build", BUILD)
        self.cli("observe", "Again.", error="corrected build")

    def test_replayed_task_and_out_of_order_events_are_ignored(self):
        self.ready()
        events = sbteam.read_events(self.team)[0]
        with (self.team / sbteam.BOARD).open("a") as f:
            f.write(json.dumps(events[0]) + "\n")
            f.write(json.dumps(dict(events[0], id=2)) + "\n")
        self.assertTrue(review.needed(self.task()))
        self.assertNotIn(2, sbteam.fold(sbteam.read_events(self.team)[0])["tasks"])
        self.assertGreater(self.observe()["event"]["id"], events[-1]["id"])

    def test_criteria_examples_and_errors(self):
        self.cli("want")
        examples = ["Token: expires after an hour.", "Reads ~/config first.", "A bearer token is refused."]
        self.post(type="update", set={"accept": examples})
        self.cli("spec", "--base", BASE)
        self.assertEqual(self.task()["review"]["spec"]["accept"], examples)
        self.post(type="update", set={"accept": [examples[0], "See /home/alice/file."]})
        self.cli("spec", "--base", BASE, error="Criterion 2 looks like it includes private details")

    def test_reviewer_prompts_and_correction_reason(self):
        self.ready()
        self.publish("review", "", state="running", who="alice/reader")
        for role in ("test", "builder"):
            self.cli("prompt", role, error="different agents")
        first = self.cli("prompt", "reviewer")
        self.assertNotIn(TEST, json.dumps(first))
        self.observe()
        self.assertIn(TEST, json.dumps(self.cli("prompt", "reviewer")))
        self.cli("fault", "implementation", "Boundary is inclusive.")
        self.assertIn("Boundary is inclusive.", self.cli("prompt", "builder", label="build")["prompt"])

    def test_new_base_invalidates_results_and_waits_for_new_work(self):
        self.ready()
        self.passed()
        old = self.status()["revision"]
        self.cli("spec", "--base", "d" * 40, "--why", "The target branch moved.")
        self.assertEqual(review.verdict(self.task(), BUILD, TEST), "waiting")
        self.cli("observe", "Fine.", revision=old, error="revision changed")
        self.cli("observe", "Fine.", error="new build")

    def test_hostile_events_cannot_approve(self):
        self.ready()
        self.observe()
        self.compare()
        data = self.status()
        event = dict(type="review", op="verdict", by="alice", task=1, result="passed", text="Fine.",
                     inputs=data["inputs"], revision=data["revision"], ts=5, id=20, **{"as": "reader"})
        state = {"tasks": {1: self.task()}}
        for key in ("task", "inputs", "op", "revision", "id", "by", "as", "text", "ts", "result", "fault"):
            for value in ([], {}, False, -1, "\x1b[2J"):
                review.fold(state, {**event, key: value})
                self.assertEqual(review.verdict(state["tasks"][1], BUILD, TEST), "waiting", (key, value))
        self.cli("spec", "--base=--output=oops", error="full base")
        self.cli("observe", "two\nlines", error="printable")
        self.cli("observe", "See /home/alice/check.", error="private")
        self.cli("observe", "Token=example", error="private")


class IndependentTests(Board):
    def git(self, folder, *args):
        return subprocess.check_output(["git", "-C", folder, "-c", "user.name=alice",
                                        "-c", "user.email=alice@example.net", *args], text=True).strip()

    def commit(self, **files):
        for name, text in files.items():
            (self.repo / name).write_text(text)
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "Private intent in history")
        return self.git(self.repo, "rev-parse", "HEAD")

    def prepare(self, wrong_test=False):
        self.repo = self.team / "repo.git"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        base = self.commit(existing="assert qualifies(2)", behavior="def qualifies(n): return n > 1")
        self.start(base)
        operator = ">" if wrong_test else ">="
        expectation = "" if wrong_test else "not "
        build = self.commit(behavior=f"def qualifies(n): return n {operator} 0",
                            author="assert qualifies(1)" if wrong_test else "assert qualifies(0)")
        self.git(self.repo, "checkout", "-q", "--detach", base)
        test = self.commit(independent=f"assert {expectation}qualifies(0)")
        self.publish("build", build, base)
        self.publish("test", test, base)
        return base, build, test

    def run_tests(self, folder, *files):
        return subprocess.run([sys.executable, "-I", "-c", "\n".join((folder / f).read_text() for f in files)],
                              capture_output=True).returncode

    def test_independent_check_finds_miss_and_reveals_intent_only_after_observation(self):
        base, build, test = self.prepare()
        folders = []
        for role in ("builder", "test"):
            data = self.cli("prompt", role, "--checkout", label="build" if role == "builder" else role)
            self.assertIn(CRITERIA[0], data["prompt"])
            self.assertNotIn(build, json.dumps(data))
            self.assertNotIn("n >= 0", data["prompt"])
            folder = Path(data["checkout"])
            self.assertEqual(self.git(folder, "rev-parse", "HEAD"), base)
            self.assertTrue((folder / "existing").exists())
            self.assertFalse((folder / "independent").exists())
            self.assertFalse((folder / "author").exists())
            self.assertNotIn(str(folder), (self.team / sbteam.BOARD).read_text())
            folders.append(folder)
        self.assertNotEqual(*folders)
        self.git(self.repo, "checkout", "-q", "--detach", build)
        self.assertEqual(self.run_tests(self.repo, "behavior", "existing", "author"), 0)
        self.cli("prompt", "reviewer", "--checkout", error="observation")
        first = self.cli("prompt", "reviewer")
        self.assertIn("n >= 0", first["prompt"])
        for s in (CRITERIA[0], "Private intent", "assert not qualifies(0)"):
            self.assertNotIn(s, json.dumps(first))
        obs = self.observe()
        check = Path(self.cli("prompt", "reviewer", "--checkout")["checkout"])
        self.assertEqual(self.run_tests(check, "behavior", "existing", "author"), 0)
        self.assertNotEqual(self.run_tests(check, "behavior", "existing", "author", "independent"), 0)
        self.assertFalse((self.repo / "independent").exists())
        second = self.cli("compare", "failed", "Independent test failed at zero.")
        for s in (CRITERIA[0], "Zero qualifies.", "n >= 0", "assert not qualifies(0)", "failed at zero"):
            self.assertIn(s, second["prompt"])
        self.assertLess(obs["event"]["id"], sbteam.last_id(self.team))
        self.cli("verdict", "failed", "Zero must fail.", "--fault", "implementation")
        self.assertEqual(self.status()["role"], "build")

    def test_mistaken_independent_test_goes_to_its_author(self):
        _, build, test = self.prepare(wrong_test=True)
        self.git(self.repo, "checkout", "-q", "--detach", build)
        self.cli("observe", "Only numbers above zero qualify.")
        check = Path(self.cli("prompt", "reviewer", "--checkout")["checkout"])
        self.assertNotEqual(self.run_tests(check, "behavior", "independent"), 0)
        self.cli("compare", "failed", "The test expects zero to qualify.")
        result = self.cli("verdict", "failed", "Zero is not positive.", "--fault", "test")
        self.assertEqual(result["event"]["to"], "alice/test")
        self.assertEqual(self.status()["role"], "test")
        self.assertEqual(review.verdict(self.task(), build, test), "failed")

    def test_base_or_empty_publication_cannot_be_reviewed(self):
        base, build, test = self.prepare()
        self.git(self.repo, "checkout", "-q", "--detach", base)
        self.git(self.repo, "commit", "--allow-empty", "-qm", "Empty")
        empty = self.git(self.repo, "rev-parse", "HEAD")
        for stage, good in (("build", build), ("test", test)):
            self.publish(stage, base, base)
            self.cli("observe", "Looks good.", error="must change the base")
            self.publish(stage, empty, base)
            self.cli("observe", "Looks good.", error="diff is empty")
            self.assertNotIn("round", self.task()["review"])
            self.publish(stage, good, base)

    def test_empty_commit_does_not_correct_a_failure(self):
        base, build, _ = self.prepare()
        self.cli("fault", "implementation", "Broken boundary.")
        self.git(self.repo, "checkout", "-q", "--detach", build)
        self.git(self.repo, "commit", "--allow-empty", "-qm", "Empty")
        self.publish("build", self.git(self.repo, "rev-parse", "HEAD"), base)
        self.cli("observe", "Changed.", error="earlier rejection")

    def test_changed_commit_with_same_files_does_not_clear_failed_comparison(self):
        base, _, _ = self.prepare()
        self.observe()
        self.cli("compare", "failed", "Zero qualifies.")
        self.git(self.repo, "commit", "--allow-empty", "-qm", "Empty")
        self.publish("test", self.git(self.repo, "rev-parse", "HEAD"), base)
        self.cli("observe", "Fine.", label="second", error="files failed comparison")

    def test_render_nul_as_text(self):
        base, build, _ = self.prepare()
        self.git(self.repo, "checkout", "-q", "--detach", build)
        self.publish("build", self.commit(behavior="abc\0hidden behavior"), base)
        prompt = self.cli("prompt", "reviewer")["prompt"]
        self.assertIn(r"abc\x00hidden behavior", prompt)
        self.assertNotIn("\x00", prompt)

    def test_preflight_refuses_large_test_before_observation_or_comparison(self):
        base, _, _ = self.prepare()
        self.publish("test", self.commit(independent="x" * (1024 * 1024)), base)
        last = sbteam.last_id(self.team)
        self.cli("observe", "Fine.", error="too large")
        self.assertEqual(sbteam.last_id(self.team), last)
        # Simulate a board with a prior observation from an older client.
        status = self.status()
        self.post(type="review", op="observe", revision=status["revision"], inputs=status["inputs"],
                  text="Seen.", **{"as": "reader"})
        self.cli("compare", "passed", "Fine.", error="too large")
        self.assertNotIn("compare", self.task()["review"]["round"])
        self.cli("verdict", "passed", "Fine.", error="Compare")

    def test_repository_missing_before_each_step(self):
        self.prepare()
        away = self.team / "away"
        self.repo.rename(away)
        self.cli("observe", "Fine.", error="repository")
        self.assertNotIn("round", self.task()["review"])
        away.rename(self.repo)
        self.observe()
        self.repo.rename(away)
        self.cli("compare", "passed", "Fine.", error="repository")
        self.assertNotIn("compare", self.task()["review"]["round"])

    def test_checkout_reuse_and_cleanup_preserves_work(self):
        self.prepare()
        def checkout(role, label):
            return Path(self.cli("prompt", role, "--checkout", label=label)["checkout"])
        build = checkout("builder", "build")
        self.assertEqual(build, checkout("builder", "build"))
        (build / "existing").write_text("work in progress")
        test = checkout("test", "test")
        self.git(test, "commit", "--allow-empty", "-qm", "Unpushed")
        self.observe()
        combined = checkout("reviewer", "reader")
        self.assertEqual(combined, checkout("reviewer", "reader"))
        self.cli("compare", "passed", "Checks passed.")
        self.cli("verdict", "passed", "As specified.")
        self.post(type="done")
        self.status()
        self.assertFalse(combined.exists())
        self.assertEqual((build / "existing").read_text(), "work in progress")
        self.assertEqual(self.git(test, "log", "-1", "--format=%s"), "Unpushed")

    def test_interrupted_checkout_never_leaves_a_partial_copy(self):
        self.prepare()
        with mock.patch.object(review, "_git", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.cli("prompt", "builder", "--checkout", label="build")
        private = Path(os.environ["HOME"]) / ".sharedbox" / "team" / "alpha"
        self.assertFalse([p for p in private.rglob("*") if p.is_dir() and p.name != "review-1"])
