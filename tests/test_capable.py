"""Placement by what a task needs (lib/sbcapable.py and its part of lib/sbplace.py), with made-up machines and providers.
Stdlib only, no network, SSH or T3:
    python3 -m unittest tests.test_capable -v"""

import argparse
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcapable as c  # noqa: E402
import sbplace as p  # noqa: E402
import test_place as base  # noqa: E402

SHA, OTHER = base.SHA, "b" * 40
SHOP = "github.com/ada/shop"


def block(**kw):
    return "Fix the cart\n\n```treehouse-needs\n" + "".join(f"{k}: {v}\n" for k, v in kw.items()) + "```\n"


class World(base.FakeWorld):
    """Birchbox (here, 8 cores), oakbox (24, the fastest) and elmbox (12). Each answers about itself."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.home = tempfile.mkdtemp()
        self.dry, self.asks, self.cache, self.threads = kw.get("dry", False), [], {}, {}
        self.mute, self.on_ask = set(), None
        self.reports = {n: {
            "v": 1, "projects": {SHOP: f"p-{n[:3]}"}, "scratch": f"s-{n[:3]}", "clones": {}, "env": self.links.get(n, "e-birch"),
            "ready": {"claudeAgent": "claudeAgent"}, "billing": {"claudeAgent": "subscription"}, "router": {}, "paused": [],
            "providers": {"claudeAgent": {"at": 990, "ok": True, "models": ["big-model", "m"]}},
            "tools": {"node": {"installed": True, "version": "22.4.0"}}, "commit": True, "agents": {"claudeAgent": True}}
            for n in self.boxes}

    def dry_run(self): return self.dry
    def answers(self): return self.cache
    def keep_answers(self, new, now): self.cache.update(json.loads(json.dumps(new)))
    def started(self, name, start): return None if name in self.mute else self.threads.get((name, start), "")

    def check(self, names, q):
        self.asks.append(sorted(names))
        if self.on_ask:
            self.on_ask(self, names)
        return {n: json.loads(json.dumps(self.reports[n])) for n in names if n not in self.mute}


class Needs(unittest.TestCase):
    """What is written in the task."""

    def test_a_block(self):
        n = c.parse(block(project="git@github.com:Ada/Shop.git", commit=SHA, tools="node >=22 <25, ffmpeg, python3 3.12", model="m"), key=p.repo_key)
        self.assertEqual((n["project"], n["commit"], n["model"]), (SHOP, SHA, "m"))
        self.assertEqual(n["tools"], [{"name": "node", "spec": ">=22 <25"}, {"name": "ffmpeg", "spec": ""}, {"name": "python3", "spec": "3.12"}])
        self.assertIsNone(c.parse("Fix ```treehouse-needs``` in the docs"))
        self.assertNotIn("birchbox", c.without_block(block(project="github.com/ada/birchbox")))

    def test_what_cant_be_read_says_what_to_write(self):
        for kw, want in ((dict(project="shop"), "folder name isn't enough"), (dict(commit="main"), "full commit id"),
                         (dict(tools="node; rm -rf x"), "names with versions"), (dict(isolation="vm"), "only be worktree"), (dict(color="red"), "lines are")):
            with self.assertRaisesRegex(c.Unclear, want):
                c.parse(block(**kw), key=p.repo_key)
        for text in (block() + block(), "```treehouse-needs\nmodel: m\n"):
            with self.assertRaises(c.Unclear):
                c.parse(text)

    def test_versions(self):
        for have, spec, ok in (("22.4.0", ">=22 <25", True), ("25.0", ">=22 <25", False), ("3.12.4", "3.12", True), ("3.1", "3.12", False),
                               ("3.12", "==3.12.0", True), ("1.9", ">=1.10", False), ("18.2.1", ">=22", False), ("5", "=5", True)):
            self.assertEqual(c.version_ok(have, spec), ok, (have, spec))
        for text, want in (("v22.4.0", "22.4.0"), ("go version go1.23.4 linux/amd64", "1.23.4"), ("Python 3.12.4", "3.12.4"),
                           ("ffmpeg version 7.1 Copyright (c) 2000-2024", "7.1"), ("no idea", "")):
            self.assertEqual(c.read_version(text), want, text)

    def test_a_question_from_another_machine_is_checked(self):
        q = c.question(c.parse(block(project=SHOP, commit=SHA, tools="node >=22")))
        self.assertEqual(c.clean_question(q)["tools"], [{"name": "node", "version": True}])
        for bad in ([], {}, {**q, "commit": "--all"}, {**q, "tools": [{"name": "-x"}]}, {**q, "tools": [{"name": "a b"}]}, {**q, "start": "x"},
                    {**q, "project": "../x"}):
            self.assertIsNone(c.clean_question(bad), bad)


class Start(unittest.TestCase):
    def setUp(self):
        self.state, self.n = {}, 0

    def go(self, w, now=1000.0, tool="delegate_task", text=None, transcript=None, **inp):
        self.n += 1
        field = "task" if tool == "delegate_task" else "message"
        inp = {field: text or block(project=SHOP), "title": "Cart", **({"isolation": "worktree"} if tool == "delegate_task" else {}), **inp}
        ev = {"session_id": "s1", "tool_name": "mcp__t3-code__" + tool, "tool_input": inp, "permission_mode": "bypassPermissions",
              "tool_use_id": f"call{self.n}", **({"transcript_path": transcript} if transcript else {})}
        return p.place(ev, w, lambda fn: fn(self.state), now)

    def to(self, w, **kw):
        return self.go(w, **kw)[0]["to"]

    # ---- filter first, score after

    def test_the_fastest_machine_loses_when_it_cant_run_it(self):
        def broken(**kw):
            w = World()
            w.reports["oakbox"].update(kw)
            return w
        full = block(project=SHOP, commit=SHA, tools="node >=22")
        self.assertEqual(self.to(World(), text=full), "oakbox")
        for kw, why in ((dict(tools={"node": {"installed": False}}), "node isn't installed"),
                        (dict(tools={"node": {"installed": True, "version": "18.2.1"}}), "node 18.2.1 is installed, the task needs >=22"),
                        (dict(ready={}), "no saved sign-in"),
                        (dict(agents={"claudeAgent": False}), "Claude Code isn't installed"),
                        (dict(providers={"claudeAgent": {"at": 990, "ok": False, "models": []}}), "provider didn't accept it"),
                        (dict(env="e-other"), "link changed"),
                        (dict(billing={"claudeAgent": "api_key"}), "paid key")):
            self.state.clear()
            e, out = self.go(broken(**kw), text=full)
            self.assertEqual(e["to"], "elmbox", why)
            self.assertIn(why, e["rejected"]["oakbox"])
        for kw, why in ((dict(tools={}), "didn't say if it has node"), (dict(tools={"node": {"installed": True, "version": ""}}), "can't be read"),
                        (dict(providers={"claudeAgent": {"at": 1000 - p.PROVIDER_MAX, "ok": True, "models": ["big-model"]}}), "hasn't confirmed"),
                        (dict(projects={"github.com/bob/shop": "p-x"}), "doesn't have the project yet")):
            self.state.clear()
            e, out = self.go(broken(**kw), text=full)
            self.assertEqual(e["to"], "elmbox", why)
            self.assertIn(why, e["unknown"]["oakbox"])

    def test_different_revisions(self):
        only_here = {"url": base.URL, "sha": SHA, "branch": "", "tip": False}
        w = World(facts=only_here)
        w.info["oakbox"]["back"] = w.info["elmbox"]["back"] = ""
        w.reports["oakbox"]["commit"] = False
        e, out = self.go(w, text=block(project=SHOP, commit=SHA))
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("nowhere to fetch it from", e["rejected"]["oakbox"])
        self.assertIn(f"`git fetch -q origin && git switch -q --detach {SHA}`", out["updatedInput"]["task"])
        w.info["oakbox"]["back"] = "ada@birchbox"            # it can fetch from here
        self.state.clear()
        e, out = self.go(w, text=block(project=SHOP, commit=SHA))
        self.assertEqual(e["to"], "oakbox")
        self.assertIn(f"ada@birchbox:{base.TREE} {SHA}", out["updatedInput"]["task"])

    def test_a_commit_only_another_machine_has(self):
        w = World(facts=lambda ref: {"url": base.URL, "sha": SHA, "branch": "main", "tip": True} if ref == "HEAD" else None)
        w.reports["oakbox"]["commit"] = w.reports["birchbox"]["commit"] = False
        e, out = self.go(w, text=block(commit=OTHER))
        self.assertEqual(e["to"], "elmbox")
        self.assertIn(OTHER, out["updatedInput"]["task"])
        self.assertIn("nothing here says", e["unknown"]["oakbox"])

    def test_this_machine_is_judged_too(self):
        w = World()
        w.data["birchbox"] = base.box(64)                    # by far the roomiest
        self.assertEqual(self.to(w), "birchbox")
        w.reports["birchbox"]["tools"] = {"node": {"installed": False}}
        e, _ = self.go(w, text=block(tools="node"))
        self.assertEqual(e["to"], "oakbox")
        self.assertIn("birchbox can't take it: node isn't installed", e["why"])

    def test_a_start_here_is_pinned_to_its_commit_too(self):
        w = World(facts=lambda ref: {"url": base.URL, "sha": OTHER if ref == OTHER else SHA, "branch": "main", "tip": ref != OTHER})
        w.data["birchbox"] = base.box(64)
        e, out = self.go(w, text=block(commit=OTHER))
        self.assertEqual(e["to"], "birchbox")
        self.assertIn(f"git switch -q --detach {OTHER}", out["updatedInput"]["task"])
        self.assertNotIn("environmentId", out["updatedInput"].get("target") or {})

    def test_a_shell_job_can_use_any_machine_without_a_sign_in(self):
        n = c.needs(tools=["node"], shell=True)
        for r in ({}, {"ready": {}, "providers": {}}, {"paused": [{"instance": "claudeAgent", "until": 9e9}]}):
            got = c.judge(n, {"name": "oakbox", "report": {**World().reports["oakbox"], **r}, "sids": ["claudeAgent"]}, 1000)
            self.assertEqual(got["state"], "ok")

    def test_nothing_changes_without_declared_needs(self):
        w = World()
        w.reports = None                                     # would fail if anything looked
        e, out = self.go(w, text="Fix the cart")
        self.assertEqual((e["to"], w.asks), ("oakbox", []))
        self.assertNotIn("start id", out["updatedInput"]["task"])
        self.assertFalse({"launches", "told"} & set(self.state))

    def test_what_tied_work_here_still_does(self):
        w = World(ties="the checkout has uncommitted changes")
        e, _ = self.go(w, isolation="shared", role="review")
        self.assertEqual((e["to"], e["why"]), ("birchbox", "the checkout has uncommitted changes"))
        self.assertEqual(self.to(w, text=block(tools="node") + "Test http://localhost:3000/x"), "birchbox")
        e, out = self.go(w, target={"environmentId": "e-elm"})
        self.assertEqual((e["to"], out), ("elmbox", None))
        self.assertEqual(w.asks, [])

    def test_a_missing_project_is_brought_there_for_the_next_start(self):
        w = World()
        w.reports["oakbox"]["projects"] = {}
        self.assertEqual(self.to(w), "elmbox")
        self.assertEqual([a for a, _ in w.jobs], [("_route-prepare", "oakbox")])

    # ---- none qualifies, or the call says something else

    def test_reasons_when_no_machine_can_run_it(self):
        w = World()
        for n in w.reports:
            w.reports[n]["tools"] = {"node": {"installed": False}}
        w.mute = {"elmbox"}
        e, out = self.go(w, text=block(tools="node"))
        text = out["permissionDecisionReason"]
        self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"))
        for want in ("birchbox (here): node isn't installed", "oakbox: node isn't installed", "elmbox: not known", "make the call again"):
            self.assertIn(want, text)
        e, out = self.go(w, text=block(tools="node"))        # it insists
        self.assertEqual((e["to"], out), ("birchbox", None))
        w.reports["oakbox"]["tools"] = {"node": {"installed": True}}
        self.assertEqual(self.to(w, now=1003.0, text=block(tools="node")), "oakbox")     # installed since: seen at once

    def test_a_call_that_contradicts_its_needs_is_told_once(self):
        for kw, want in ((dict(text=block(project="github.com/ada/other")), "another project"), (dict(text=block(model="m")), "another model"),
                         (dict(text=block(provider="codex")), "another provider"), (dict(text=block(commit="main")), "can't be read"),
                         (dict(text=block(isolation="worktree"), isolation="shared", role="review"), "checkout of its own")):
            e, out = self.go(World(), **kw)
            self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"), kw)
            self.assertIn(want, out["permissionDecisionReason"])
            self.assertEqual(self.to(World(), **kw), "birchbox")
        self.assertEqual(self.to(World(), text=block(model="m", provider="claudeAgent"), target={"model": "m"}), "oakbox")

    # ---- asked again at the start

    def test_the_chosen_machine_is_asked_again_and_replaced_once(self):
        w = World()
        self.go(w)
        self.assertEqual(w.asks, [["birchbox", "elmbox", "oakbox"]])
        self.go(w, now=1005.0, text=block(project=SHOP) + "b")
        self.assertEqual(len(w.asks), 1)                     # a burst doesn't ask each time
        w.reports["oakbox"]["ready"] = {}                    # signed out since
        self.state.clear()
        e, _ = self.go(w, now=1100.0, text=block(project=SHOP) + "c")
        self.assertEqual((e["to"], w.asks[1:], e["refused_at_start"]), ("elmbox", [["oakbox"], ["elmbox"]], ["oakbox"]))
        self.assertEqual(len(self.state["launches"]), 1)
        w = World()                                          # both refuse: no third machine is tried
        self.state.clear()
        w.boxes["ashbox"], w.links["ashbox"], w.data["ashbox"] = "100.64.0.4", "e-ash", base.box(11)
        w.reports["ashbox"] = {**w.reports["elmbox"], "env": "e-ash"}
        self.go(w)
        w.mute = {"oakbox", "elmbox"}
        e, _ = self.go(w, now=1100.0, text=block(project=SHOP) + "d")
        self.assertEqual((e["to"], w.asks[1:]), ("birchbox", [["oakbox"], ["elmbox"]]))
        self.assertIn("oakbox", self.state["down"])

    # ---- one effective start

    def answered(self, call, text, error=True):
        log = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        self.addCleanup(os.remove, log.name)
        with log:
            log.write(json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": call, "is_error": error, "content": text}]}}))
        return log.name

    def test_a_clear_refusal_goes_to_one_other_machine(self):
        w = World()
        e1, _ = self.go(w, clientRequestId="r1")
        e2, _ = self.go(w, now=1001.0, transcript=self.answered("call1", "environment not found"), clientRequestId="r1")
        self.assertEqual((e1["to"], e2["to"], e2["refused_starts"]), ("oakbox", "elmbox", [e1["start"]]))
        w.boxes["ashbox"], w.links["ashbox"], w.data["ashbox"] = "100.64.0.4", "e-ash", base.box(40)
        w.reports["ashbox"] = {**w.reports["elmbox"], "env": "e-ash"}
        e3, _ = self.go(w, now=1002.0, transcript=self.answered("call2", "environment not found"), clientRequestId="r1")
        self.assertEqual(e3["to"], "birchbox")
        got = p.needs_week([e1, e2, e3], [e1, e2, e3], 1003.0)
        self.assertEqual((got["needs"], got["refused"], got["retried"]), (3, 2, 1))

    def test_a_late_acknowledgement_never_starts_it_twice(self):
        for inp in ({}, {"clientRequestId": "r1"}):
            self.state.clear()
            w = World()
            e, out = self.go(w, **inp)
            self.assertIn(c.start_note(e["start"]).strip(), out["updatedInput"]["task"])
            late = self.answered(f"call{self.n}", "Request timed out")
            for mute, threads, now, want in (
                    (set(), {}, 1005.0, "isn't clear yet"), ({"oakbox"}, {}, 1900.0, "doesn't answer"),
                    (set(), {("oakbox", e["start"]): "t-9"}, 1005.0, "T3 thread t-9")):
                w.mute, w.threads = mute, threads
                held, out = self.go(w, now=now, transcript=late, **inp)
                self.assertEqual((held["to"], out["permissionDecision"]), ("", "deny"))
                self.assertIn(want, out["permissionDecisionReason"])
            self.assertEqual(len(self.state["launches"]), 1)
            w.mute, w.threads = set(), {}                    # it certainly never arrived
            self.assertEqual(self.to(w, now=1000.0 + p.SETTLE, transcript=late, **inp), "elmbox")

    def test_the_same_request_twice_at_once(self):
        w, inner = World(), []

        def meanwhile(_, names):
            w.on_ask = None
            inner.append(self.go(World(), clientRequestId="same")[0]["to"])
        w.on_ask = meanwhile
        e, out = self.go(w, clientRequestId="same")
        self.assertEqual((inner, e["to"], out["permissionDecision"], len(self.state["launches"])), (["oakbox"], "", "deny", 1))

    def test_three_reviewers_with_one_task_all_start(self):
        w = World()
        self.go(w)
        ok = self.answered("call1", "started", error=False)
        self.assertTrue(self.to(w, transcript=ok))
        self.assertEqual(len(self.state["launches"]), 2)

    def test_a_refused_model_doesnt_rule_the_machine_out_for_other_work(self):
        w = World()
        self.go(w)
        e, _ = self.go(w, transcript=self.answered("call1", "model_unavailable private words"))
        self.assertEqual(e["to"], "elmbox")
        self.assertNotIn("private words", json.dumps([e, self.state]))
        self.assertNotIn("bad", self.state)
        self.assertEqual(self.to(w, text=block(project=SHOP) + "x", target={"model": "m"}), "oakbox")
        self.assertEqual(self.to(w, now=1000.0 + p.BAD_FOR, text=block(project=SHOP) + "y"), "oakbox")

    def test_what_an_error_says(self):
        for text, want in (("model_unavailable", "model"), ("Environment not found", "refused"), ("Request timed out", "unclear"),
                           ("connection rejected", "unclear"), ("something new", "unclear"), ("HTTP 502 unavailable", "unclear")):
            self.assertEqual(c.failure(text), want, text)

    # ---- allowances

    def plan(self, w, **left):
        w.cfg = {"ROUTER": "1"}
        for n, (share, resets) in left.items():
            w.reports[n]["router"] = {"claudeAgent": {"driver": "claudeAgent", "billing": "subscription", "plan_units": 1.0, "agents": 0,
                                                      "windows": [{"kind": "week", "left": share, "resets_at": resets, "read_at": 995}]}}
        return w

    def test_two_machines_on_one_allowance_dont_double_it(self):
        w = self.plan(World(), birchbox=(0.12, 90000), oakbox=(0.12, 90000), elmbox=(0.9, 50000))
        got = [self.to(w, text=block(project=SHOP) + str(i)) for i in range(4)]
        self.assertEqual(got[0], "oakbox")                   # room for one more on the shared plan...
        self.assertEqual(got[-1], "elmbox")                  # ...and not for another, on either machine that uses it
        subs = {n: r["router"] for n, r in w.reports.items()}
        self.assertEqual(c.groups(subs, 1000), [[("birchbox", "claudeAgent"), ("oakbox", "claudeAgent")], [("elmbox", "claudeAgent")]])
        both = c.shared(subs, {"claudeAgent": [{"ts": 1000, "n": 1, "on": "oakbox"}]}, "birchbox", 1000)
        self.assertEqual([both[n]["claudeAgent"]["coming"] for n in ("birchbox", "oakbox", "elmbox")], [1, 1, 0])
        self.assertEqual(both["oakbox"]["claudeAgent"]["windows"][0]["left"], 0.12)

    def test_a_used_up_plan_rules_out_every_machine_on_it_and_no_other_work(self):
        w = self.plan(World(), birchbox=(0.5, 90000), oakbox=(0.5, 90000), elmbox=(0.9, 50000))
        w.pauses["claudeAgent"] = {"until": 5000, "why": "private words"}
        for r in w.reports.values():
            r["ready"]["codex"], r["billing"]["codex"], r["agents"]["codex"] = "codex", "subscription", True
            r["providers"]["codex"] = {"at": 990, "ok": True, "models": ["other"]}
        e, _ = self.go(w)
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("used up", e["rejected"]["oakbox"])
        self.assertIn("used up", e["rejected"]["birchbox"])
        self.assertNotIn("private words", json.dumps(e))
        self.assertEqual(self.to(w, text=block(provider="codex"), target={"providerInstanceId": "codex", "model": "other"}), "oakbox")

    def test_the_router_may_take_another_sign_in_of_the_same_company(self):
        w = self.plan(World())
        for r in w.reports.values():
            r["ready"]["second"], r["billing"]["second"] = "claudeAgent", "subscription"
            r["providers"]["second"] = r["providers"]["claudeAgent"]
        w.reports["oakbox"]["paused"] = [{"instance": "claudeAgent", "scope": "account", "until": 5000, "at": 900, "label": "Plan"}]
        e, out = self.go(w)
        self.assertEqual((e["to"], out["updatedInput"]["target"]["providerInstanceId"]), ("oakbox", "second"))
        e, out = self.go(w, text=block() + "b", target={"providerInstanceId": "claudeAgent"}, now=1050.0)
        self.assertNotEqual(e["to"], "oakbox")               # named by the caller: never another one

    def test_an_odd_report_about_plans_costs_no_start(self):
        for odd in ("x", [{"instance": "claudeAgent", "until": 5000}], [{"until": "soon"}], 7):
            self.assertEqual(p.paused_there({"paused": odd}, "claudeAgent", "m", 1000), 0)

    def test_a_known_allowance_id_beats_names_and_readings(self):
        a, b_ = {"driver": "codex", "allowance": "aa"}, {"driver": "codex", "allowance": "bb"}
        self.assertTrue(c.same_allowance(("one", a), ("two", a), 1000))
        self.assertFalse(c.same_allowance(("one", a), ("one", b_), 1000))
        self.assertTrue(c.same_allowance(("one", a), ("one", {"driver": "codex"}), 1000))

    def test_two_machines_on_one_plan_and_a_third_on_another_while_it_is_used_up(self):
        """Hosts on allowance A are out, the one on B fills up, and commands run everywhere all the while."""
        w = World()
        for n, a in (("birchbox", "A"), ("oakbox", "A"), ("elmbox", "B")):
            w.reports[n]["allowances"] = {"claudeAgent": a}
        w.reports["oakbox"]["paused"] = [{"instance": "claudeAgent", "scope": "account", "until": 5000, "at": 900, "label": "Plan"}]
        w.pauses["claudeAgent"] = {"until": 5000}
        self.assertEqual(self.to(w), "elmbox")
        w.data["elmbox"].update(load1=30, load5=30)          # full
        e, out = self.go(w, text=block() + "b")
        self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"))
        for n in w.reports:
            self.assertEqual(c.judge(c.needs(shell=True), {"name": n, "report": w.reports[n]}, 1000)["state"], "ok")
        w.pauses, w.reports["oakbox"]["paused"] = {}, []     # looked again after the reset
        self.assertEqual(self.to(w, now=1100.0, text=block() + "c"), "oakbox")

    def test_updates_to_the_parent_need_a_way_back(self):
        w = World()
        w.th["id"] = "t-parent"
        w.info["elmbox"].update(tell=True, env="e-elm")
        ask = block() + "Send progress to me with t3_thread_send"
        with mock.patch("sbtell.note", return_value=" tell-note"):
            e, out = self.go(w, text=ask)
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("can't send updates", e["rejected"]["oakbox"])
        self.assertTrue(out["updatedInput"]["task"].endswith(" tell-note"))
        with mock.patch("sbtell.note", side_effect=OSError):       # no address, no move, and it counts once
            e, _ = self.go(w, text=ask + " soon")
        self.assertEqual((e["to"], [x["to"] for x in self.state["sent"]], [x["to"] for x in self.state["launches"]]),
                         ("birchbox", ["elmbox", "birchbox"], ["elmbox", "birchbox"]))

    def test_no_time_left_to_ask_again(self):
        w = World()
        self.go(w)
        with mock.patch.object(p, "ASK_UNTIL", -1):
            self.assertEqual(self.to(w, now=1100.0, text=block() + "b"), "birchbox")

    # ---- the launch tool, the dry run, the report

    def test_a_thread_launch(self):
        ws = {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True}
        e, out = self.go(World(), tool="t3_thread_launch", text=block(project=SHOP, commit=SHA, isolation="worktree"), workspaceStrategy=ws)
        got = out["updatedInput"]
        self.assertEqual((e["to"], got["environmentId"], got["projectId"]), ("oakbox", "e-oak", "p-oak"))
        self.assertIn(SHA, got["message"].split("```")[-1])
        self.assertIn(e["start"], got["message"])

    def test_the_dry_run_only_watches(self):
        w = World(dry=True)
        w.reports["oakbox"]["ready"] = {}
        e, out = self.go(w)
        self.assertEqual((e["to"], w.asks), ("oakbox", []))  # where it goes without the filter
        self.assertNotIn("launches", self.state)
        p.with_state(w.home)(lambda s: s.update(self.state))
        before = p.with_state(w.home)(lambda s: json.loads(json.dumps(s)))
        with mock.patch.object(p.time, "time", return_value=1001.0):
            self.assertEqual(p.route_compare(w, json.loads(json.dumps({"ask": e["compare"], "to": "oakbox", "ts": 1000.0, "title": "Cart"}))), "elmbox")
        row = p.read_log(w.home)[-1]
        self.assertEqual((row["tool"], row["real"], row["would"], row["to"]), ("compare", "oakbox", "elmbox", ""))
        self.assertIn("ms", row)
        self.assertNotIn("Fix the cart", json.dumps(row))
        self.assertNotIn(SHA, json.dumps(row))
        self.assertEqual(p.with_state(w.home)(lambda s: json.loads(json.dumps(s))), before)
        self.assertEqual(p.needs_week([row], [], 1002.0)["differ"], 1)

    def test_explain(self):
        w = World()
        w.reports["oakbox"]["tools"], w.mute = {"node": {"installed": False}}, {"elmbox"}
        w.data["oakbox"].update(agents=7, person=True)
        with mock.patch.object(p.time, "time", return_value=1000.0), mock.patch.object(p, "ready_logins", return_value={"claudeAgent": "claudeAgent"}):
            d = p.explain(w, c.needs(tools=["node >=22"], provider="claude", model="m"), base.ROOT)
            w.links, w.reports["oakbox"]["projects"] = {}, {}     # a command needs no T3 there
            shell = p.explain(w, c.needs(shell=True), base.ROOT)
        self.assertEqual({m["name"]: m["state"] for m in d["machines"]}, {"birchbox": "eligible", "oakbox": "refused", "elmbox": "unknown"})
        self.assertEqual((d["to"], d["summary"]), ("birchbox", {"eligible": 1, "refused": 1, "unknown": 1}))
        self.assertEqual(shell["to"], "oakbox")
        text = c.explain_text(d)
        for want in ("node isn't installed", "it didn't say what it has", "1 can run it, 1 can't, 1 not known", "It would start on birchbox"):
            self.assertIn(want, text)
        self.assertFalse({"agents", "person"} & set(json.dumps(d).replace('"', " ").split()))
        self.assertNotIn("launches", p.with_state(w.home)(dict))

    def test_the_options(self):
        with tempfile.NamedTemporaryFile("w+") as f:
            f.write(block(tools="node >=22"))
            f.flush()
            n = p.needs_from(argparse.Namespace(needs=f.name, shell=True))
        self.assertEqual((n["tools"], n["shell"]), ([{"name": "node", "spec": ">=22"}], True))


class Answer(unittest.TestCase):
    """What a machine says about itself."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.bin = os.path.join(self.home, ".local", "bin")
        os.makedirs(self.bin)

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)

    def test_programs(self):
        env = p.tool_env(self.home)
        self.tool("treetool", "echo treetool v2.3.4")
        self.tool("treestuck", "sleep 60 & sleep 60")
        self.assertEqual(p.tool_fact("treetool", True, env), {"installed": True, "version": "2.3.4"})
        self.assertEqual(p.tool_fact("treetool", False, env), {"installed": True})
        self.assertEqual(p.tool_fact("treenone", True, env), {"installed": False})
        shim = os.path.join(self.home, "sharedbox-route-shim")
        open(shim, "w").close()
        os.chmod(shim, 0o755)
        os.symlink(shim, os.path.join(self.bin, "treeshim"))
        self.assertEqual(p.tool_fact("treeshim", True, env), {"installed": False})      # what it stands for isn't there
        self.assertEqual(env["PATH"].split(":")[-2:], ["/usr/bin", "/bin"])
        t = time.monotonic()
        with mock.patch.object(p, "TOOL_WAIT", 0.2):
            self.assertEqual(p.tool_fact("treestuck", True, env), {"installed": True, "version": ""})
        self.assertLess(time.monotonic() - t, 5)

    def test_a_commit_in_a_real_repository(self):
        def git(*a):
            return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.net", *a], cwd=self.home, check=True,
                                  capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "one")
        self.assertIs(p.has_commit(self.home, git("rev-parse", "HEAD")), True)
        self.assertIs(p.has_commit(self.home, OTHER), False)
        self.assertIsNone(p.has_commit(self.home, OTHER, git=lambda *a, **k: (124, "", "")))

    def test_the_whole_answer_and_a_start_that_arrived(self):
        t3 = os.path.join(self.home, ".t3")
        os.makedirs(os.path.join(t3, "userdata"))
        q = c.clean_question({"v": 1, "tools": [{"name": "sh"}]})
        with mock.patch.dict(os.environ, {"T3CODE_HOME": t3}):
            self.assertIsNone(p.started_here(self.home, "th-" + "0" * 16))
            r = p.check_report(self.home, q)                 # no T3 yet: a command can run here all the same
            self.assertEqual(c.judge(c.needs(tools=["sh"], shell=True), {"name": "oakbox", "report": r}, 1)["state"], "ok")
            con = sqlite3.connect(os.path.join(t3, "userdata", "statev2.sqlite"))
            con.execute("CREATE TABLE projection_projects (project_id, workspace_root, deleted_at, archived_at)")
            con.execute("CREATE TABLE orchestration_v2_projection_messages (thread_id, role, created_at, payload_json)")
            start = c.start_id("k", "call1", 1)
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t-1', 'user', ?, ?)",
                        (time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), json.dumps({"text": "x" + c.start_note(start)})))
            con.commit()
            con.close()
            self.assertEqual(p.check_report(self.home, {**q, "start": start}), {"v": 1, "started": "t-1"})
            self.assertEqual(p.started_here(self.home, "th-" + "0" * 16), "")
            r = p.check_report(self.home, q)
        self.assertEqual((r["tools"], r["commit"], r["projects"]), ({"sh": {"installed": True}}, None, {}))
        self.assertNotIn(self.home, json.dumps(r))

    def test_an_older_machine_that_doesnt_know_the_question(self):
        w = p.World(mock.Mock(boxes=lambda cfg: {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}), {}, "ada", self.home)
        w.here, w.dest = lambda: "birchbox", lambda n: n
        for r in (subprocess.CompletedProcess([], 2, "", "invalid choice"), subprocess.CompletedProcess([], 0, "[]", "")):
            with mock.patch.object(p.subprocess, "run", return_value=r):
                self.assertEqual(w.check(["oakbox"], c.question(c.needs())), {})
                self.assertIsNone(w.started("oakbox", "th-" + "0" * 16))

    def test_the_commands(self):
        ap = argparse.ArgumentParser()
        p.add_parsers(ap.add_subparsers(), mock.Mock(boxes=lambda cfg: {}), {}, "ada", self.home, None)
        a = ap.parse_args(["_route-check"])
        with mock.patch("sys.stdin", io.StringIO('{"v": 1, "commit": "--all"}')), self.assertRaises(SystemExit):
            a.fn(a)
        a = ap.parse_args(["balance", "--explain", "--project", "shop"])
        with self.assertRaisesRegex(SystemExit, "folder name"):
            a.fn(a)


if __name__ == "__main__":
    unittest.main()
