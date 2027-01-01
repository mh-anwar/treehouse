"""Placement by what a task needs (lib/sbcapable.py and its part of lib/sbplace.py), with made-up machines and providers.
Stdlib only, no network, SSH or T3:
    python3 -m unittest tests.test_capable -v"""

import argparse
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcapable as c  # noqa: E402
import sbplace as p  # noqa: E402
import sbstarts as st  # noqa: E402
import test_place as base  # noqa: E402

SHA, OTHER = base.SHA, "b" * 40
SHOP = "github.com/ada/shop"


def block(**kw):
    return "Fix the cart\n\n```treehouse-needs\n" + "".join(f"{k}: {v}\n" for k, v in kw.items()) + "```\n"


def failure(code):
    """How T3 says that it started nothing."""
    return json.dumps({"_tag": "OrchestratorMcpFailure", "code": code, "message": "private words"})


def sign_in(driver="claudeAgent", **kw):
    return {"driver": driver, "billing": "subscription", "never": False, "allowance": "", "worked": 0, "paused": None, "plan": None,
            "seen": {"at": 990, "ok": True, "offers": True}, **kw}


def plan(left, resets, **kw):
    return {"windows": [{"kind": "week", "left": left, "resets_at": resets, "read_at": 995}], "plan_units": 1.0, "agents": 0, "burn": 0.0,
            "recent_starts": 0.0, "preference": "normal", "refused": "", "until": 0, **kw}


class World(base.FakeWorld):
    """Birchbox (here, 8 cores), oakbox (24, the fastest) and elmbox (12). Each answers about itself."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        self.dry, self.asks, self.cache, self.threads = kw.get("dry", False), [], {}, {}
        self.mute, self.on_ask = set(), None
        self.said = {n: {
            "v": 1, "project": f"p-{n[:3]}", "scratch": f"s-{n[:3]}", "env": self.links.get(n, "e-birch"), "recipe": "",
            "tools": {"node": {"installed": True, "version": "22.4.0"}}, "commit": True, "programs": {"claudeAgent": True, "codex": True},
            "sign_ins": {"claudeAgent": sign_in()}} for n in self.boxes}

    def add_ash(self, cores):
        self.boxes["ashbox"], self.links["ashbox"], self.data["ashbox"] = "100.64.0.4", "e-ash", base.box(cores)
        self.said["ashbox"] = json.loads(json.dumps({**self.said["elmbox"], "env": "e-ash", "project": "p-ash"}))

    def dry_run(self): return self.dry
    def answers(self): return self.cache
    def keep_answers(self, new, now): self.cache.update(json.loads(json.dumps(new)))
    def started(self, name, start): return None if name in self.mute else self.threads.get((name, start), "")

    def check(self, names, q, wait=0):
        self.asks.append(sorted(names))
        if self.on_ask:
            self.on_ask(self, names)
        return {n: json.loads(json.dumps(self.said[n])) for n in names if n not in self.mute}


class Needs(unittest.TestCase):
    """What is written in the task."""

    def test_a_block(self):
        n = c.parse(block(project="git@github.com:Ada/Shop.git", commit=SHA, tools="node >=22 <25, ffmpeg, python3 3.12", model="m"), key=p.repo_key)
        self.assertEqual((n["project"], n["commit"], n["model"]), (SHOP, SHA, "m"))
        self.assertEqual(n["tools"], [{"name": "node", "spec": ">=22 <25"}, {"name": "ffmpeg", "spec": ""}, {"name": "python3", "spec": "3.12"}])
        self.assertIsNone(c.parse("Fix ```treehouse-needs``` in the docs"))
        self.assertEqual(c.parse(block(model="m").replace("\n", "\r\n"))["model"], "m")
        self.assertEqual(c.parse(block(attempt=3))["attempt"], 3)
        self.assertNotIn("birchbox", c.without_block(block(project="github.com/ada/birchbox")))

    def test_what_cant_be_read_says_what_to_write(self):
        for kw, want in ((dict(project="shop"), "folder name isn't enough"), (dict(commit="main"), "full commit id"),
                         (dict(tools="node; rm -rf x"), "names with versions"), (dict(isolation="vm"), "only be worktree"), (dict(color="red"), "lines are")):
            with self.assertRaisesRegex(c.Unclear, want):
                c.parse(block(**kw), key=p.repo_key)
        for text in (block() + block(), "```treehouse-needs\nmodel: m\n"):
            with self.assertRaises(c.Unclear):
                c.parse(text)

    def test_only_a_fence_of_its_own_counts(self):
        """An example in a task about the docs is no need."""
        inner = "```treehouse-needs\nmodel: m\n```"
        for text in (f"````markdown\n{inner}\n````", f"~~~\n{inner}\n~~~", "\n".join("    " + x for x in inner.split("\n")),
                     "\t" + inner.replace("\n", "\n\t"), "\n".join("> " + x for x in inner.split("\n")), "```text\n```treehouse-needs\nmodel: m\n"):
            self.assertIsNone(c.parse(text), text)
            self.assertEqual(c.without_block(text), text)
        self.assertEqual(c.parse(f"````md\n{inner}\n````\n\n{inner}\n")["model"], "m")
        self.assertEqual(c.without_block(f"a\n{inner}\nb"), "a\nb")

    def test_versions(self):
        for have, spec, ok in (("22.4.0", ">=22 <25", True), ("25.0", ">=22 <25", False), ("3.12.4", "3.12", True), ("3.1", "3.12", False),
                               ("3.12", "==3.12.0", True), ("1.9", ">=1.10", False), ("18.2.1", ">=22", False), ("5", "=5", True)):
            self.assertEqual(c.version_ok(have, spec), ok, (have, spec))
        for name, text, want in (
                ("node", "v22.4.0", "22.4.0"), ("go", "go version go1.23.4 linux/amd64", "1.23.4"), ("python3", "Python 3.12.4", "3.12.4"),
                ("ffmpeg", "ffmpeg version 7.1 Copyright (c) 2000-2024", "7.1"), ("ffmpeg", "ffmpeg version n6.1.1 Copyright (c) 2000-2023", "6.1.1"),
                ("ffmpeg", "ffmpeg version git-abc Copyright (c) 2000-2023", ""), ("jq", "jq-1.7.1", "1.7.1"), ("less", "less 643 (PCRE2)", "643"),
                ("java", 'openjdk version "17.0.1" 2021-10-19', "17.0.1"), ("x", "Released in 2024", ""), ("x", "see http://1.2.3.4:80", ""), ("x", "", "")):
            self.assertEqual(c.read_version(name, text), want, text)

    def test_a_question_from_another_machine_is_checked(self):
        q = c.question(c.parse(block(project=SHOP, commit=SHA, tools="node >=22")))
        self.assertEqual(c.clean_question(q)["tools"], [{"name": "node", "version": True}])
        for bad in ([], {}, {**q, "commit": "--all"}, {**q, "tools": [{"name": "-x"}]}, {**q, "tools": [{"name": "a b"}]}, {**q, "tools": [{"name": "../x"}]},
                    {**q, "tools": [{"name": "bin/x"}]}, {**q, "tools": [{"name": "x>=1/y"}]}, {**q, "tools": [{"name": ["x"]}]}, {**q, "tools": "x"},
                    {**q, "agent": "nobody"}, {**q, "model": "a b"}, {**q, "v": True}, {**q, "commit": 5}, {**q, "start": "x"},
                    {**q, "project": "../x"}):
            self.assertIsNone(c.clean_question(bad), bad)


    def test_an_answer_is_rebuilt_from_what_has_the_right_form(self):
        q = c.question(c.needs(project=SHOP, commit=SHA, tools=["node >=22"]), "claudeAgent", "claudeAgent", "m")
        good = World().said["oakbox"]
        good["sign_ins"]["claudeAgent"].update(plan=plan(0.5, 5000), paused={"until": 5000, "at": 900, "all": True})
        self.assertEqual(c.clean_answer(good, q, 1000)["sign_ins"], good["sign_ins"])
        for odd in (None, [], "x", {}, {"v": True}, {"v": 2}):
            self.assertIsNone(c.clean_answer(odd, q, 1000))
        for junk in ([], [1], "x", 7, True, None, {"node": []}, {"node": {"installed": "yes"}}, {"claudeAgent": 1}, {"claudeAgent": {"driver": []}}, float("nan")):
            for k in good:
                if k != "v":
                    a = c.clean_answer({**good, k: junk}, q, 1000)
                    row = c.judge(c.needs(project=SHOP, commit=SHA, tools=["node >=22"]), {
                        "name": "oakbox", "answer": a, "project": a["project"], "sids": ["claudeAgent"],
                        "subs": {sid: x for (_, sid), x in c.shared({"oakbox": a["sign_ins"]}, {}, "b", 1000).items()}}, 1000)
                    if k in ("project", "tools", "programs", "sign_ins") or k == "commit" and junk is not True:
                        self.assertNotEqual(row["state"], "ok", (k, junk))
        for k in ("at", "ok", "offers"):
            x = sign_in(seen={"at": 990, "ok": True, "offers": True, k: "x"})
            seen = c.clean_sign_in(x, 1000)["seen"]
            self.assertTrue(seen is None or seen["offers"] is None)
        self.assertTrue(c.clean_sign_in(sign_in(never="no"), 1000)["never"])

    def test_an_info_with_parts_of_the_wrong_kind(self):
        d = {"v": 1, "projects": {"a": "p", "b": 1}, "ready": [], "router": {"x": 1, "y": {}}, "clones": 7, "envs": "x", "env": 5}
        got = c.clean_info(d)
        self.assertEqual((got["projects"], got["ready"], got["router"], got["clones"], got["envs"], got["env"]), ({"a": "p"}, {}, {"y": {}}, {}, [], ""))
        for back, want in (("ada@birchbox", "ada@birchbox"), ("-oProxyCommand=x", ""), ("a b", ""), ("x;y", ""), ("a`b`", ""), (["x"], "")):
            self.assertEqual(c.clean_info({"back": back})["back"], want)


class Start(unittest.TestCase):
    def setUp(self):
        self.state, self.n, self.book = {}, 0, st.Ledger(tempfile.mkdtemp(dir=sbtestenv.TMP))

    def go(self, w, now=1000.0, tool="delegate_task", text=None, transcript=None, codex=False, **inp):
        self.n += 1
        w.book = self.book
        field = "task" if tool == "delegate_task" else "message"
        inp = {field: text or block(project=SHOP), "title": "Cart", **({"isolation": "worktree"} if tool == "delegate_task" else {}), **inp}
        inp = {k: v for k, v in inp.items() if v is not None}
        ev = {"session_id": "s1", "tool_name": "mcp__t3-code__" + tool, "tool_input": inp, "permission_mode": "bypassPermissions",
              "tool_use_id": f"call{self.n}", **({"transcript_path": transcript} if transcript else {}), **({"turn_id": "t"} if codex else {})}
        return p.place(ev, w, lambda fn: fn(self.state), now)

    def rows(self, now=1000.0):
        return self.book.read(now)

    def again(self):
        """A new day: nothing was started or refused."""
        self.state.clear()
        self.book = st.Ledger(tempfile.mkdtemp(dir=sbtestenv.TMP))

    def to(self, w, **kw):
        return self.go(w, **kw)[0]["to"]

    # ---- filter first, score after

    def test_link_quality_and_large_transfers_in_explanations_and_starts(self):
        with self.assertRaises(c.Unclear):
            c.parse(block(transfer="sometimes"))
        for data, why in (({"wifi": True}, "Wi-Fi"), ({"link": {"kind": "wired", "at": 800}}, "out of date"),
                          ({"reply_ms": 600}, "slowly"), ({"disk_free_b": 1 << 30}, "disk space")):
            self.again()
            w = World()
            w.data["oakbox"].update(data)
            e, _ = self.go(w, text=block(transfer="large"))
            self.assertEqual(e["to"], "elmbox")
            self.assertIn(why, e["rejected"]["oakbox"])
            with mock.patch.object(p.time, "time", return_value=1000.0):
                result = p.explain(w, c.needs(shell=True), base.ROOT)
            self.assertEqual(result["to"], "elmbox")
        self.again()
        w = World()
        w.data["oakbox"]["wifi"] = True
        w.said["oakbox"]["project"] = ""
        self.assertEqual(self.to(w), "elmbox")
        self.assertFalse(w.jobs)

    def test_large_transfer_refused_when_here_is_full_and_no_peer_has_a_suitable_link(self):
        for hot, load, reason in ((True, 0, "past its limits"), (False, 8, "no room")):
            with self.subTest(hot=hot, load=load):
                self.again()
                w = World(hot=hot)
                w.data["birchbox"].update(load1=load, load5=load)
                w.data["oakbox"]["link"] = {"kind": "wired", "at": 909}
                w.data["elmbox"]["wifi"] = True
                with mock.patch.object(p.time, "time", return_value=1000.0):
                    result = p.explain(w, c.needs(transfer="large"), base.ROOT)
                e, out = self.go(w, text=block(transfer="large"))
                self.assertEqual((result["to"], e["to"], self.rows()), ("", "", []))
                self.assertEqual(result["summary"]["refused"], 3)
                self.assertEqual(out["permissionDecision"], "deny")
                self.assertIn("out of date", e["rejected"]["oakbox"])
                self.assertIn("Wi-Fi", e["rejected"]["elmbox"])
                self.assertIn(reason, e["rejected"]["birchbox"])
                self.assertIn(reason, out["permissionDecisionReason"])
                self.assertFalse(w.jobs)
                w.data["oakbox"]["link"]["at"] = 1001
                self.assertEqual(self.to(w, now=1001, text=block(transfer="large")), "oakbox")

    def test_missing_pressure_readings_do_not_hide_a_known_limit(self):
        w = World()
        w.data["oakbox"] = {"ncpu": 24, "load1": 1, "psi_mem": 12}
        e, _ = self.go(w, text=block(transfer="large"))
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("past its limits", e["rejected"]["oakbox"])
        self.again()
        w.cfg = {"BALANCE_MEM_PSI": "0"}
        self.assertEqual(self.to(w, text=block(transfer="large")), "oakbox")

    def test_large_transfer_respects_explicit_placement_on_wifi(self):
        w = World(hot=True)
        w.data["oakbox"]["wifi"] = True
        e, out = self.go(w, text=block(transfer="large"), target={"environmentId": "e-oak"})
        self.assertEqual((e["to"], out["updatedInput"]["target"], w.asks), ("oakbox", {"environmentId": "e-oak"}, []))

    def test_auto_never_relies_on_cached_matching_billing_or_guessed_allowances(self):
        w = World(cfg={"ROUTER": "1"})
        for said in w.said.values():
            said["sign_ins"]["claudeAgent"]["allowance"] = "a" * 16
        self.assertEqual(self.to(w), "oakbox")
        for i, mismatch in enumerate((dict(allowance="b" * 16), dict(allowance=""), dict(allowance="invalid"), dict(billing="proxy"))):
            w.said["oakbox"]["sign_ins"]["claudeAgent"] = sign_in(**mismatch)
            e, out = self.go(w, text=block() + str(i), now=1001 + i)
            self.assertIn("same account", e["rejected"]["oakbox"])
            self.assertNotIn("b" * 16, json.dumps([e, out]))
            self.assertNotEqual(e["to"], "oakbox")
        w.said["birchbox"]["sign_ins"] = {}
        self.assertFalse(self.to(w, text=block() + "missing"))

    def test_the_fastest_machine_loses_when_it_cant_run_it(self):
        def broken(**kw):
            w = World()
            w.said["oakbox"].update(kw)
            return w
        full = block(project=SHOP, commit=SHA, tools="node >=22")
        self.assertEqual(self.to(World(), text=full), "oakbox")
        def signed(**kw):
            return dict(sign_ins={"claudeAgent": sign_in(**kw)})
        for kw, why in ((dict(tools={"node": {"installed": False}}), "node isn't installed"),
                        (dict(tools={"node": {"installed": True, "version": "18.2.1"}}), "node 18.2.1 is installed, the task needs >=22"),
                        (dict(sign_ins={}), "no saved sign-in"), (dict(programs={"claudeAgent": False}), "Claude Code isn't installed"),
                        (signed(seen={"at": 990, "ok": False, "offers": None}), "provider didn't accept it"), (dict(env="e-other"), "link changed"),
                        (signed(billing="api_key"), "paid key"), (signed(never=True), "no new work")):
            self.again()
            e, out = self.go(broken(**kw), text=full)
            self.assertEqual(e["to"], "elmbox", why)
            self.assertIn(why, e["rejected"]["oakbox"])
        for kw, why in ((dict(tools={}), "didn't say if it has node"), (dict(tools=["node"]), "didn't say if it has node"),
                        (dict(tools={"node": {"installed": True, "version": ""}}), "can't be read"), (dict(programs={}), "didn't say if Claude Code"),
                        (signed(seen={"at": 1000 - p.PROVIDER_MAX, "ok": True, "offers": True}), "hasn't confirmed"),
                        (dict(project=""), "doesn't have the project yet")):
            self.again()
            e, out = self.go(broken(**kw), text=full)
            self.assertEqual(e["to"], "elmbox", why)
            self.assertIn(why, e["unknown"]["oakbox"])

    def test_different_revisions(self):
        only_here = {"url": base.URL, "sha": SHA, "branch": "", "tip": False}
        w = World(facts=only_here)
        w.info["oakbox"]["back"] = w.info["elmbox"]["back"] = ""
        w.said["oakbox"]["commit"] = False
        e, out = self.go(w, text=block(project=SHOP, commit=SHA))
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("nowhere to fetch it from", e["rejected"]["oakbox"])
        self.assertIn(f"`git fetch -q origin && git switch -q --detach {SHA}`", out["updatedInput"]["task"])
        w.info["oakbox"]["back"] = "ada@birchbox"            # it can fetch from here
        self.again()
        e, out = self.go(w, text=block(project=SHOP, commit=SHA))
        self.assertEqual(e["to"], "oakbox")
        self.assertIn(f"ada@birchbox:{base.TREE} {SHA}", out["updatedInput"]["task"])

    def test_a_commit_only_another_machine_has(self):
        w = World(facts=lambda ref: {"url": base.URL, "sha": SHA, "branch": "main", "tip": True} if ref == "HEAD" else None)
        w.said["oakbox"]["commit"] = w.said["birchbox"]["commit"] = False
        e, out = self.go(w, text=block(commit=OTHER))
        self.assertEqual(e["to"], "elmbox")
        self.assertIn(OTHER, out["updatedInput"]["task"])
        self.assertIn("nothing here says", e["unknown"]["oakbox"])

    def test_this_machine_is_judged_too(self):
        w = World()
        w.data["birchbox"] = base.box(64)                    # by far the roomiest
        self.assertEqual(self.to(w, text=block() + "a"), "birchbox")
        w.said["birchbox"]["tools"] = {"node": {"installed": False}}
        e, _ = self.go(w, now=1050.0, text=block(tools="node"), title="b")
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
        for r in ({}, {"sign_ins": {}, "programs": {}}):
            got = c.judge(n, {"name": "oakbox", "answer": {**World().said["oakbox"], **r}, "sids": ["claudeAgent"]}, 1000)
            self.assertEqual(got["state"], "ok")

    def test_nothing_changes_without_declared_needs(self):
        w = World()
        w.said = None                                        # would fail if anything looked
        e, out = self.go(w, text="Fix the cart")
        self.assertEqual((e["to"], w.asks), ("oakbox", []))
        self.assertNotIn("start id", out["updatedInput"]["task"])
        self.assertFalse({"start", "plan", "model"} & set(e))
        self.assertFalse(os.path.exists(self.book.path))
        self.assertIsNone(self.go(w, text="Fix it", target={"environmentId": "e-elm"})[1])

    def test_what_tied_work_here_still_does(self):
        w = World(ties="the checkout has uncommitted changes")
        e, out = self.go(w, isolation="shared", role="review")
        self.assertEqual((e["to"], e["why"]), ("birchbox", "the checkout has uncommitted changes"))
        self.assertEqual(out["updatedInput"]["task"], block(project=SHOP) + st.note(e["start"]))
        self.assertEqual(self.to(w, text=block(tools="node") + "Test http://localhost:3000/x"), "birchbox")
        e, out = self.go(w, target={"environmentId": "e-elm"}, text=block() + "b")
        self.assertEqual((e["to"], out["updatedInput"]["target"]), ("elmbox", {"environmentId": "e-elm"}))
        self.assertEqual(w.asks, [])

    def test_a_missing_project_is_brought_there_for_the_next_start(self):
        w = World()
        w.said["oakbox"]["project"] = ""
        self.assertEqual(self.to(w), "elmbox")
        self.assertEqual([a for a, _ in w.jobs], [("_route-prepare", "oakbox")])

    # ---- none qualifies, or the call says something else

    def test_reasons_when_no_machine_can_run_it(self):
        w = World()
        for n in w.said:
            w.said[n]["tools"] = {"node": {"installed": False}}
        w.mute = {"elmbox"}
        e, out = self.go(w, text=block(tools="node"))
        text = out["permissionDecisionReason"]
        self.assertEqual((e["to"], out["permissionDecision"], self.rows()), ("", "deny", []))
        self.assertIn("refused", p.report_text({**p.report(w), "decisions": [e]}))
        for want in ("birchbox (here): node isn't installed", "oakbox: node isn't installed", "elmbox: not known", "make the call again"):
            self.assertIn(want, text)
        e, out = self.go(w, text=block(tools="node"))        # it insists, and that start counts like any other
        self.assertEqual((e["to"], [r["to"] for r in self.rows()]), ("birchbox", ["birchbox"]))
        w.said["oakbox"]["tools"] = {"node": {"installed": True}}
        w.threads = {("birchbox", e["start"]): "t-1"}
        e, out = self.go(w, now=1200.0, text=block(tools="node"))
        self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"))
        self.assertIn("T3 thread t-1", out["permissionDecisionReason"])

    def test_what_was_missing_is_seen_as_soon_as_it_is_there(self):
        w = World()
        for n in w.said:
            w.said[n]["tools"] = {"node": {"installed": False}}
        self.assertEqual(self.to(w, text=block(tools="node")), "")
        w.said["oakbox"]["tools"] = {"node": {"installed": True}}
        self.assertEqual(self.to(w, now=1003.0, text=block(tools="node")), "oakbox")

    def test_a_call_that_contradicts_its_needs_is_told_once(self):
        for kw, want in ((dict(text=block(project="github.com/ada/other")), "another project"), (dict(text=block(model="m")), "another model"),
                         (dict(text=block(provider="codex")), "another provider"), (dict(text=block(commit="main")), "can't be read"),
                         (dict(text=block(isolation="worktree"), isolation="shared", role="review"), "checkout of its own")):
            self.again()
            e, out = self.go(World(), **kw)
            self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"), kw)
            self.assertIn(want, out["permissionDecisionReason"])
            e, out = self.go(World(), **kw)
            self.assertEqual((e["to"], len(self.rows())), ("birchbox", 1))
        self.again()
        self.assertEqual(self.to(World(), text=block(model="m", provider="claudeAgent"), target={"model": "m"}), "oakbox")

    # ---- asked again at the start

    def test_the_chosen_machine_is_asked_again_and_replaced_once(self):
        w = World()
        self.go(w)
        self.assertEqual(w.asks, [["birchbox", "elmbox", "oakbox"]])
        self.go(w, now=1005.0, text=block(project=SHOP) + "b")
        self.assertEqual(len(w.asks), 1)                     # a burst doesn't ask each time
        w.said["oakbox"]["sign_ins"] = {}                    # signed out since
        self.again()
        e, _ = self.go(w, now=1100.0, text=block(project=SHOP) + "c")
        self.assertEqual((e["to"], w.asks[1:], e["refused_at_start"]), ("elmbox", [["oakbox"], ["elmbox"]], ["oakbox"]))
        self.assertEqual([r["to"] for r in self.rows(1100.0)], ["elmbox"])
        w = World()                                          # both refuse: no third machine is tried
        self.again()
        w.add_ash(11)
        self.go(w)
        w.mute = {"oakbox", "elmbox"}
        e, _ = self.go(w, now=1100.0, text=block(project=SHOP) + "d")
        self.assertEqual((e["to"], w.asks[1:]), ("birchbox", [["oakbox"], ["elmbox"], ["birchbox"]]))
        self.assertIn("oakbox", self.state["down"])

    def test_this_machine_is_asked_again_too(self):
        w = World()
        w.data["birchbox"] = base.box(64)
        self.assertEqual(self.to(w, text=block(tools="node") + "a"), "birchbox")
        w.said["birchbox"]["tools"] = {"node": {"installed": False}}
        self.assertEqual(self.to(w, now=1300.0, text=block(tools="node") + "b"), "oakbox")

    def test_a_machine_without_room_gets_nothing(self):
        w = World()
        w.said["birchbox"]["tools"] = {"node": {"installed": False}}
        w.data["oakbox"].update(load1=24.0, load5=24.0)
        w.data["elmbox"].update(load1=12.0, load5=12.0)
        e, out = self.go(w, text=block(tools="node"))
        self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"))
        self.assertIn("no room", e["rejected"]["oakbox"])

    def test_no_time_left_to_ask_again(self):
        w = World()
        self.go(w)
        w.left = lambda: 1.0
        e, _ = self.go(w, now=1100.0, text=block() + "b")
        self.assertEqual((e["to"], len(w.asks)), ("birchbox", 1))

    # ---- one effective start

    def answered(self, call, text, error=True):
        log = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        self.addCleanup(os.remove, log.name)
        with log:
            log.write(json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": call, "is_error": error, "content": text}]}}))
        return log.name

    def held(self, w, want="", **kw):
        before = self.rows(kw.get("now", 1000.0))
        e, out = self.go(w, **kw)
        self.assertEqual((e["to"], (out or {}).get("permissionDecision")), ("", "deny"), (e, kw))
        self.assertIn(want, out["permissionDecisionReason"])
        self.assertEqual(len(self.rows(kw.get("now", 1000.0))), len(before))
        return out["permissionDecisionReason"]

    def test_a_clear_refusal_goes_to_one_other_machine(self):
        w = World()
        e1, _ = self.go(w, clientRequestId="r1")
        e2, _ = self.go(w, now=1001.0, transcript=self.answered("call1", failure("invalid_request")), clientRequestId="r1")
        self.assertEqual((e1["to"], e2["to"], e2["refused_starts"]), ("oakbox", "elmbox", [e1["start"]]))
        w.add_ash(40)
        e3, _ = self.go(w, now=1002.0, transcript=self.answered("call2", failure("invalid_request")), clientRequestId="r1")
        self.assertEqual(e3["to"], "birchbox")
        got = p.needs_week([e1, e2, e3], [e1, e2, e3], 1003.0)
        self.assertEqual((got["needs"], got["refused"], got["retried"]), (3, 2, 1))
        e4, out = self.go(w, now=1003.0, transcript=self.answered("call3", failure("invalid_request")), clientRequestId="r1")
        self.assertEqual((e4["to"], out["permissionDecision"]), ("", "deny"))        # this machine refused it as well

    def test_a_start_that_was_refused_here_isnt_tried_here_again(self):
        w = World()
        w.data["birchbox"] = base.box(64)
        self.assertEqual(self.to(w), "birchbox")
        self.assertEqual(self.to(w, transcript=self.answered("call1", failure("invalid_request"))), "oakbox")

    def test_only_t3s_own_words_prove_that_nothing_started(self):
        for text in ("invalid response", "status unavailable", "model_unavailable after timeout", "model_unavailable", "Environment not found",
                     json.dumps({"code": "model_unavailable"}), failure("orchestration_error"), failure("provider_unavailable"), "x" + failure("invalid_request"),
                     json.dumps({"_tag": "OrchestratorMcpFailure", "code": ["model_unavailable"]}), "[]", ""):
            self.again()
            w = World()
            e, _ = self.go(w)
            w.threads = {("oakbox", e["start"]): "t-9"}
            self.held(w, "T3 thread t-9", now=2500.0, transcript=self.answered(f"call{self.n}", text))
        self.assertEqual(st.result({"is_error": True, "content": [{"type": "text", "text": failure("model_unavailable")}]}), "model")

    def test_a_late_acknowledgement_never_starts_it_twice(self):
        for inp in ({}, {"clientRequestId": "r1"}):
            self.again()
            w = World()
            e, out = self.go(w, **inp)
            self.assertIn(st.note(e["start"]), out["updatedInput"]["task"])
            late = self.answered(f"call{self.n}", "Request timed out")
            for mute, threads, now, want in (
                    (set(), {}, 1005.0, "in two minutes"), ({"oakbox"}, {}, 1900.0, "can't be found out"),
                    (set(), {("oakbox", e["start"]): "t-9"}, 1005.0, "T3 thread t-9")):
                w.mute, w.threads = mute, threads
                self.held(w, want, now=now, transcript=late, **inp)
            w.mute, w.threads = set(), {}                    # it certainly never arrived
            self.assertEqual(self.to(w, now=1000.0 + st.SETTLE, transcript=late, **inp), "elmbox")

    def test_a_cut_off_or_missing_transcript_proves_nothing(self):
        w = World()
        e, _ = self.go(w)
        w.threads = {("oakbox", e["start"]): "t-9"}
        for kw in ({"transcript": self.answered("another call", "x")}, {"transcript": "/nonexistent"}, {"codex": True}):
            self.held(w, "t-9", now=2000.0, **kw)

    def test_the_same_task_without_its_block_or_on_another_way(self):
        w = World()
        e, _ = self.go(w, clientRequestId="r1")
        w.threads = {("oakbox", e["start"]): "t-9"}
        for kw in (dict(text="Fix the cart"), dict(text="  Fix  the cart\n"), dict(text="Fix the cart", clientRequestId="r1"),
                   dict(text="Something else", clientRequestId="r1"), dict(title="Other"), dict(target={"model": "m"}),
                   dict(text="Fix the cart", isolation="shared"), dict(target={"environmentId": "e-elm"}), dict(tool="t3_thread_launch"),
                   dict(tool="create_threads", task=None, message=None, threads=[{"prompt": "Fix the cart"}])):
            self.held(w, "t-9", now=1500.0, **kw)
        self.assertTrue(self.to(w, now=1500.0, text=block(project=SHOP, attempt=2)))          # said to be wanted
        self.assertTrue(self.to(w, now=1500.0, text="Fix the shop"))

    def test_attempt_is_a_way_on_from_every_state(self):
        w = World()
        self.go(w, clientRequestId="r1")
        w.mute = {"oakbox", "elmbox", "birchbox"}
        text = self.held(w, "attempt: 2", now=1300.0, clientRequestId="r1")
        self.assertNotIn("attempt: 3", text)
        w.mute = set()
        self.assertTrue(self.to(w, now=1300.0, text=block(attempt=2), clientRequestId="r1"))
        self.held(w, "attempt: 3", now=1301.0, text=block(attempt=2), clientRequestId="r1")

    def test_two_calls_at_once_start_one(self):
        for inp in ({}, {"clientRequestId": "same"}):
            for codex in (True, False):
                self.again()
                w, inner = World(), []

                def meanwhile(_, names, w=w, inner=inner, inp=inp, codex=codex):
                    w.on_ask = None
                    inner.append(self.go(World(), codex=codex, **inp)[0]["to"])
                w.on_ask = meanwhile
                e, out = self.go(w, codex=codex, **inp)
                self.assertEqual((inner, e["to"], out["permissionDecision"], len(self.rows())), (["oakbox"], "", "deny", 1))
                self.assertEqual(len(self.state["sent"]), 1)
                self.assertEqual(sum(map(len, self.state["sub_sent"].values())), 1)

    def test_many_at_once_with_a_real_file(self):
        home, outs, gate = tempfile.mkdtemp(dir=sbtestenv.TMP), [], threading.Barrier(8)

        def one(i):
            w = World()
            w.book, w.on_ask = st.Ledger(home), lambda *a: gate.wait(10)
            ev = {"session_id": "s", "turn_id": "t", "tool_name": "mcp__t3__delegate_task", "tool_use_id": f"c{i}", "permission_mode": "bypassPermissions",
                  "tool_input": {"task": block(project=SHOP), "isolation": "worktree"}}
            outs.append(p.place(ev, w, p.with_state(home), 1000.0)[0]["to"])
        ts = [threading.Thread(target=one, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual((len(outs), len([x for x in outs if x]), len(st.Ledger(home).read(1000.0))), (8, 1, 1))

    def test_three_reviewers_with_one_task_start_once_each_answer_is_there(self):
        w = World()
        self.go(w)
        ok = self.answered("call1", "started", error=False)
        self.assertTrue(self.to(w, transcript=ok))
        self.assertEqual(len(self.rows()), 2)
        self.go(w, text=block() + "b", clientRequestId="r")
        self.held(w, "already started", transcript=self.answered("call3", "started", error=False), text=block() + "b", clientRequestId="r")

    def test_a_refused_model_doesnt_rule_the_machine_out_for_other_work(self):
        w = World()
        self.go(w)
        e, _ = self.go(w, transcript=self.answered("call1", failure("model_unavailable")))
        self.assertEqual(e["to"], "elmbox")
        self.assertNotIn("private words", json.dumps([e, self.state, self.rows()]))
        self.assertNotIn("bad", self.state)
        self.assertEqual(self.to(w, text=block(project=SHOP) + "x", target={"model": "m"}), "oakbox")
        self.assertEqual(self.to(w, now=1000.0 + p.BAD_FOR, text=block(project=SHOP) + "y"), "oakbox")

    def test_a_damaged_ledger_moves_nothing_and_stays_as_it_is(self):
        good = {"v": 1, "starts": [{"task": "t", "request": "", "to": "x", "id": "i", "call": "c", "state": "open", "sub": "", "model": "", "ts": 1.0,
                                    "attempt": 1, "marked": True, "block": True}]}
        for raw in ("", "{", "[]", "null", '{"v": 1}', '{"v": 2, "starts": []}', '{"v": 1, "starts": [1]}', '{"v": 1, "starts": [{"ts": 1}]}', "[" * 100000,
                    json.dumps(good).replace('"ts": 1.0', '"ts": NaN'), json.dumps(good).replace('"open"', '"odd"')):
            self.again()
            os.makedirs(os.path.dirname(self.book.path))
            with open(self.book.path, "w") as f:
                f.write(raw)
            w = World()
            w.home = os.path.dirname(os.path.dirname(self.book.path))
            self.assertIn("can't be read", self.refused(w), raw[:50])
            self.assertIn("without clientRequestId", self.refused(w, text=block() + "b", clientRequestId="r1"))
            for _ in range(3):                               # an id alone: T3 here can tell a repeat itself
                e, out = self.go(w, text="An ordinary task", clientRequestId="r1")
                self.assertEqual((e["to"], out), ("birchbox", None))
            self.state["away"] = {st.request_key("s1", "r2"): 1000.0}
            p.with_state(w.home)(lambda s: s.update(self.state))
            self.refused(w, text="An ordinary task", clientRequestId="r2")
            self.assertEqual(self.to(w, text="An ordinary task"), "oakbox")          # placed as it always was
            with open(self.book.path) as f:
                self.assertEqual(f.read(), raw)
        old = time.time() - st.KEEP - 60
        os.utime(self.book.path, (old, old))                 # nothing it held would still count
        self.assertEqual(self.to(World(), text=block() + "b"), "oakbox")

    def test_a_start_that_cant_be_written_down_is_refused(self):
        with mock.patch.object(st.Ledger, "_save", side_effect=st.Damaged("full")):
            self.refused(World())
        self.assertEqual(self.state["sent"], [])

    def test_a_start_that_was_confirmed_isnt_repeated_when_the_ledger_breaks(self):
        w = World()
        e, _ = self.go(w)
        self.assertEqual(e["to"], "oakbox")
        with open(self.book.path, "w") as f:
            f.write("{")
        for kw in ({}, {"transcript": self.answered("call1", "started", error=False)}, {"codex": True}):
            self.refused(w, now=1300.0, **kw)

    def refused(self, w, **kw):
        e, out = self.go(w, **kw)
        self.assertEqual((e["to"], (out or {}).get("permissionDecision")), ("", "deny"), e)
        return out["permissionDecisionReason"]

    def test_a_request_id_is_tracked_with_and_without_a_block(self):
        for first, then in ((dict(text="Fix the cart"), {}), ({}, dict(text="Fix the cart")), (dict(text="Fix the cart"), dict(text="Fix the cart")),
                            ):
            self.again()
            w = World()
            e, out = self.go(w, clientRequestId="r1", **first)
            self.assertIn("start", e)
            self.assertIn(e["start"], json.dumps(out["updatedInput"]))
            w.threads = {(e["to"], e["start"]): "t-9"}
            self.held(w, "t-9", now=1300.0, clientRequestId="r1", **then)
            self.assertTrue(self.to(w, now=1300.0, text=block(project=SHOP, attempt=2), clientRequestId="r1"))
            self.assertIn("away", self.state)
        self.again()                                         # different ids without a block are different wishes, as ever
        self.assertTrue(self.to(World(), text="Fix the cart", clientRequestId="r1"))
        self.assertTrue(self.to(World(), text="Fix the cart", clientRequestId="r2"))
        self.assertTrue(self.to(World(), text="Fix the cart"))

    def test_a_plain_repeat_is_known_once_a_block_was_held_for_that_work(self):
        w = World()
        e, _ = self.go(w, text="Fix the cart", clientRequestId="r1")
        w.threads = {("oakbox", e["start"]): "t-9"}
        self.held(w, "t-9", now=1300.0)
        self.held(w, "t-9", now=1301.0, text="Fix the cart")

    def test_an_id_that_only_went_to_this_t3_goes_there_again_unchanged(self):
        for kw in (dict(text="Fix the cart on this machine"), dict(tool="create_threads", task=None, message=None, threads=[{"prompt": "on this machine"}]),
                   dict(text="Fix the cart on this machine", target={"environmentId": "e-birch"})):
            self.again()
            w = World()
            w.started = mock.Mock(side_effect=AssertionError("asked a machine"))
            e, out = self.go(w, clientRequestId="r1", **kw)
            self.assertEqual((e["to"], out, len(self.rows())), ("birchbox", None, 1))
            w = World()                                      # meanwhile the others are much roomier, and T3 said all kinds of things
            w.started = mock.Mock(side_effect=AssertionError("asked a machine"))
            for said in (None, "Request timed out", failure("invalid_request")):
                e, out = self.go(w, now=1300.0, clientRequestId="r1", transcript=said and self.answered("call1", said), **kw)
                self.assertEqual((e["to"], out, len(self.rows()), w.asks), ("birchbox", None, 1, []))
        e, out = self.go(World(), text="Fix the cart", clientRequestId="r1")          # the id counts, T3 judges the text
        self.assertEqual((e["to"], out), ("birchbox", None))
        self.held(World(), "can't be found out", now=1300.0, text=block(), clientRequestId="r1")       # with a block it is tracked as ever

    def test_a_repeat_here_brings_nothing_back_and_decides_nothing(self):
        """The router chose another sign-in for the first start. Only the very same call gets that again, and never with a yes to Codex's question."""
        import sbrouterusage
        def world(**model):
            w = World(cfg={"ROUTER": "1"})
            w.th["model"] = {"instanceId": "work", "model": "big-model", **model}
            sbrouterusage.save_state(w.home, {"subs": {sid: {"id": sid, "driver": "claudeAgent", "billing": "subscription", "windows": [
                {"kind": "week", "left": left, "resets_at": 90000, "read_at": 990}]} for sid, left in (("work", 0.2), ("spare", 1.0))}})
            return w
        text = "Fix it on this machine"
        with mock.patch.object(p, "ready_logins", return_value={"work": "claudeAgent", "spare": "claudeAgent"}):
            for codex in (False, True):
                self.again()
                _, out = self.go(world(), text=text, clientRequestId="r1", codex=codex)
                self.assertEqual(out["updatedInput"]["target"], {"providerInstanceId": "spare"})
                _, out = self.go(world(), text=" Fix it  on this machine\n", clientRequestId="r1", codex=codex)
                self.assertEqual(out, None if codex else {"updatedInput": {
                    "task": " Fix it  on this machine\n", "title": "Cart", "isolation": "worktree", "clientRequestId": "r1", "target": {"providerInstanceId": "spare"}}})
                for w, kw in ((world(), dict(target={"providerInstanceId": "work"})), (world(), dict(target={"model": "m"})), (world(), dict(title="B")),
                              (world(instanceId="other"), {})):
                    e, out = self.go(w, text=text, clientRequestId="r1", codex=codex, **kw)
                    self.assertEqual((e["to"], out), ("birchbox", None), kw)

    def test_an_id_from_here_isnt_known_on_another_machine(self):
        for kw in (dict(target={"environmentId": "e-oak"}), dict(target={"environmentId": "e-unknown"})):
            self.again()
            self.assertEqual(self.to(World(), text="Fix it on this machine", clientRequestId="r1"), "birchbox")
            self.held(World(), "attempt: 2", now=1300.0, text="Fix it on this machine", clientRequestId="r1", **kw)
            w = World()                                      # and without a usable ledger it isn't let through as one that stays here
            self.again()
            os.makedirs(os.path.dirname(self.book.path))
            with open(self.book.path, "w") as f:
                f.write("{")
            self.refused(w, text="Fix it on this machine", clientRequestId="r1", **kw)
        self.again()
        e, out = self.go(World(), text="Fix it", clientRequestId="r1", target={"environmentId": "e-oak"})
        self.assertEqual((e["to"], [r["to"] for r in self.rows()]), ("oakbox", ["oakbox"]))
        self.assertIn(st.note(e["start"]), out["updatedInput"]["task"])

    def test_requests_routed_before_an_update_count_for_their_half_hour(self):
        for kw in ({}, dict(text=block())):
            for age, held in ((60, True), (p.RETRY_WINDOW + 60, False)):
                self.again()
                self.state["attempts"] = {p.fingerprint("s1", "delegate_task", {"id": "r1"}): 1000.0 - age}
                call = {"text": "Fix the cart", "clientRequestId": "r1", **kw}
                if held:
                    self.held(World(), "already routed", **call)
                else:
                    self.assertTrue(self.to(World(), **call))
        self.again()
        self.state["attempts"] = {p.fingerprint("s1", "delegate_task", {"id": "r1"}): 1000.0}
        self.assertTrue(self.to(World(), text="Fix the cart", clientRequestId="r2"))
        self.assertTrue(self.to(World(), text=block(attempt=2), clientRequestId="r1"))

    def test_two_calls_with_one_id_while_the_ledger_is_busy(self):
        """One is noted here in the state file after the other has looked for such a note, and before that one leaves."""
        for first in ("the one that stays", "the one that leaves"):
            for kw in ({}, {"target": {"environmentId": "e-oak"}}):
                self.again()
                home = tempfile.mkdtemp(dir=sbtestenv.TMP)
                w, store, self.book = World(), p.with_state(home), st.Ledger(home)
                ev = {"session_id": "s1", "tool_name": "mcp__t3__delegate_task", "tool_use_id": "c1", "permission_mode": "bypassPermissions",
                      "tool_input": {"task": "Fix the cart", "isolation": "worktree", "clientRequestId": "r1", **kw}}
                w.book, w.home, work, here = self.book, home, p.tracked(ev, False), []
                if first == "the one that stays":
                    load = w.book._load

                    def busy():                              # inside the lock of the one that leaves
                        if here == [] and sys._getframe(1).f_code.co_name == "change":
                            here.append(p.note_local(home, work, 1000.0))
                        return load()
                    w.book._load = busy
                e, out = p.place(ev, w, store, 1000.0)
                if first == "the one that leaves":
                    here.append(p.note_local(home, work, 1000.0))
                self.assertEqual((e["to"] == "oakbox") + (here == [True]), 1, (first, kw, e, here))
                self.assertEqual(here, [first == "the one that stays"])
                self.assertEqual((out or {}).get("permissionDecision") == "deny", first == "the one that stays" and bool(kw))

    def test_a_start_noted_only_in_the_state_file_counts_like_any_other(self):
        """The ledger was locked when it started here."""
        w = World()
        w.home = os.path.dirname(os.path.dirname(self.book.path))
        store = p.with_state(w.home)
        def go(w, i, now=1000.0, **inp):
            w.book, w.home = st.Ledger(home), home
            return p.place({"session_id": "s1", "tool_name": "mcp__t3__delegate_task", "tool_use_id": f"c{i}", "permission_mode": "bypassPermissions",
                            "tool_input": {"task": "Fix the cart", "isolation": "worktree", "clientRequestId": "r1", **inp}}, w, store, now)
        import fcntl
        home = w.home
        os.makedirs(os.path.dirname(self.book.path), exist_ok=True)
        with open(self.book.path + ".lock", "w") as lock, mock.patch.object(p, "LEDGER_WAIT", 0.02):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual((go(w, 0)[0]["to"], st.Ledger(home).read(1000.0)), ("birchbox", []))
            self.assertEqual(go(World(), 1)[1], None)
        for i in range(3):                                   # free again, and the others have far more room
            e, out = go(World(), 2 + i, now=1300.0)
            self.assertEqual((e["to"], out), ("birchbox", None))
        for kw in (dict(task=block()), dict(task=block(), clientRequestId=None), dict(target={"environmentId": "e-oak"})):
            e, out = go(World(), 9, now=1300.0, **kw)
            self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"), kw)
        self.assertEqual(go(World(), 10, now=1300.0, clientRequestId="r2", task="Fix the shop")[0]["to"], "oakbox")

    def test_two_hooks_with_one_id_both_reach_this_t3(self):
        w, inner = World(), []
        w.data["birchbox"] = base.box(64)

        def meanwhile(**kw):
            w.git_facts = lambda *a, **k: w.facts
            inner.append(self.go(World(data=w.data), text="Fix the cart", clientRequestId="r1"))
            return w.facts
        w.git_facts = lambda *a, **k: meanwhile()
        e, out = self.go(w, text="Fix the cart", clientRequestId="r1")
        self.assertEqual([(x[0]["to"], x[1]) for x in (*inner, (e, out))], [("birchbox", None)] * 2)
        self.assertEqual(len(self.rows()), 1)

    def test_attempts_only_go_up(self):
        no = failure("invalid_request")
        w = World()
        self.go(w)
        self.go(w, text=block(project=SHOP, attempt=2))
        self.assertTrue(self.to(w, text=block(project=SHOP, attempt=2), transcript=self.answered("call2", no)))
        self.book.change(1000.0, lambda rows: rows.pop(0))         # the first one is over; the second was refused, its retry runs
        self.book.change(1000.0, lambda rows: rows.pop())
        self.assertTrue(self.to(w, text="Fix the cart", transcript=self.answered("call2", no)))
        self.assertEqual([r["attempt"] for r in self.rows()], [2, 2])
        w.threads = {(self.rows()[-1]["to"], self.rows()[-1]["id"]): "t-9"}
        for text in (block(project=SHOP, attempt=2), block(project=SHOP), "Fix the cart"):
            self.held(w, "attempt: 3", now=1300.0, text=text)
        self.assertTrue(self.to(w, now=1300.0, text=block(project=SHOP, attempt=5)))
        self.held(w, "attempt: 6", now=1301.0, text=block(project=SHOP, attempt=3))

    def test_what_isnt_settled_is_never_pushed_out_and_a_day_ends_it(self):
        w = World()
        e, _ = self.go(w)

        def crowd(rows):
            rows += [{**rows[0], "task": f"t{i}", "id": f"i{i}", "state": "refused"} for i in range(st.MOST + 50)]
        self.book.change(1000.0, crowd)
        self.assertEqual(len(self.rows()), st.MOST)
        w.threads = {("oakbox", e["start"]): "t-9"}
        self.held(w, "t-9", now=1000.0 + st.KEEP - 60)
        self.assertTrue(self.to(w, now=1000.0 + st.KEEP + 60))        # the same rule for reading and for writing
        with self.assertRaises(st.Damaged):
            self.book.change(1000.0 + st.KEEP + 60, lambda rows: rows.extend({**rows[0], "id": f"i{i}"} for i in range(st.MOST)))

    def test_random_histories_never_have_two_starts_of_one_task(self):
        """Whatever T3 answers, however the task is put, and whichever machine is silent: never two running, and never stuck for good."""
        rnd = random.Random(7)
        for _ in range(150):
            self.again()
            w, now, running, last, attempt, block_seen = World(), 1000.0, "", None, 1, False
            for _ in range(8):
                w.mute = {n for n in w.boxes if rnd.random() < 0.25}
                text = rnd.choice([block(project=SHOP, attempt=attempt), "Fix the cart"])
                block_seen = block_seen or "needs" in text
                inp = {"clientRequestId": "r"} if not block_seen or rnd.random() < 0.4 else {}       # with neither it would be another wish
                e, out = self.go(w, now=now, text=text, transcript=last, codex=rnd.random() < 0.3, **inp)
                if e["to"] and running:      # T3 answers a repeated id itself, on the machine that knows it
                    self.assertTrue(e.get("duplicate") and e["to"] == running == "birchbox" and inp, "a second one started")
                if e["to"]:
                    really = rnd.random() < 0.5
                    if really:
                        running = running or e["to"]
                        if "start" in e:
                            w.threads[(e["to"], e["start"])] = "t-1"
                    # T3 says nothing started only when that is so
                    last = self.answered(f"call{self.n}", rnd.choice(["Request timed out", "odd"] + ([] if really else [failure("invalid_request")])))
                now += rnd.choice([1, 130, 700])
            attempt += 1
            w.mute = set()
            self.go(w, now=now, text=block(attempt=attempt))
            self.assertGreater(len(self.rows(now)), 0)

    # ---- allowances

    def test_two_machines_on_one_allowance_dont_double_it(self):
        w = World(cfg={"ROUTER": "1"})
        for n in ("birchbox", "oakbox"):
            w.said[n]["sign_ins"]["claudeAgent"] = sign_in(allowance="a" * 16, plan=plan(0.12, 90000))
        # The other plan must be known here too before Auto can pick it on elmbox.
        w.said["elmbox"]["sign_ins"] = {}
        for n in ("birchbox", "elmbox"):
            w.said[n]["sign_ins"]["second"] = sign_in(allowance="b" * 16, plan=plan(0.9, 50000))
        got = [self.to(w, text=block(project=SHOP) + str(i)) for i in range(4)]
        self.assertEqual(got[0], "oakbox")                   # room for one more on the shared plan...
        self.assertEqual(got[-1], "elmbox")                  # ...and not for another, on either machine that uses it

    def test_ids_come_first_and_a_guess_never_joins_two(self):
        """An unnamed sign-in beside two known ones, in every order of the machines."""
        def view(names, **kw):
            signs = {n: {"claudeAgent": sign_in(allowance=a, plan=plan(0.5, 9000, agents=1), **kw.get(n, {}))} for n, a in names.items()}
            return {k[0]: v for k, v in c.shared(signs, {"claudeAgent": [{"ts": 1000, "n": 1, "on": "x"}]}, "x", 1000).items()}
        a, b_ = "a" * 16, "b" * 16
        for names in ({"x": a, "y": "", "z": b_}, {"y": a, "x": "", "z": b_}, {"z": a, "y": "", "x": b_}):
            known = {i: n for n, i in names.items() if i}
            got = view(names, **{known[a]: {"paused": {"until": 5000, "at": 900}}})
            self.assertEqual([got[known[i]]["paused"] for i in (a, b_)], [5000, 0])
            self.assertEqual([got[known[i]]["agents"] for i in (a, b_)], [2, 2])          # itself and the unnamed one, never the other
        for names in ({"x": a, "y": "", "z": a}, {"x": "", "y": a, "z": a}, {"x": a, "y": a, "z": ""}):
            self.assertEqual({v["agents"] for v in view(names).values()}, {3})
        self.assertEqual(view({"x": a, "z": b_})["z"]["coming"], 0)

    def test_a_shared_pause_ends_early_only_by_newer_proof(self):
        for worked, want in ((0, 5000), (800, 5000), (950, 0)):
            signs = {"x": {"s": sign_in(allowance="a" * 16, worked=worked)}, "y": {"s": sign_in(allowance="a" * 16, paused={"until": 5000, "at": 900})}}
            got = c.shared(signs, {}, "x", 1000)
            self.assertEqual({got[("x", "s")]["paused"], got[("y", "s")]["paused"]}, {want}, worked)

    def test_a_pause_is_remembered_while_its_machine_is_silent_or_busy(self):
        def world(**paused):
            w = World()
            for n, a in (("birchbox", "b" * 16), ("oakbox", "a" * 16), ("elmbox", "a" * 16)):
                w.said[n]["sign_ins"]["claudeAgent"]["allowance"] = a
            w.said["elmbox"]["sign_ins"]["claudeAgent"]["paused"] = paused or None
            return w
        for quiet in ("silent", "busy", "gone"):
            for scope, model, to in ((True, "m", "birchbox"), (False, "m", "oakbox"), (False, "big-model", "birchbox")):
                self.again()
                self.assertEqual(self.to(world(until=5000, at=900, all=scope), text=block() + "a"), "birchbox")
                w = world()
                if quiet == "silent":
                    w.mute = {"elmbox"}
                elif quiet == "busy":
                    w.data["elmbox"].update(load1=40, load5=40)
                else:
                    w.data["elmbox"] = None
                self.assertEqual(self.to(w, now=2000.0, text=block() + "b", target={"model": model}), to, (quiet, scope, model))
                self.assertEqual(self.to(w, now=5001.0, text=block() + "c", target={"model": model}), "oakbox")       # over
        self.again()
        self.to(world(until=5000, at=900), text=block() + "a")
        w = world()                                          # newer proof: it worked there since
        w.mute = {"elmbox"}
        w.said["oakbox"]["sign_ins"]["claudeAgent"]["worked"] = 950
        self.assertEqual(self.to(w, now=1700.0, text=block() + "b"), "oakbox")

    def test_an_older_answer_never_takes_a_newer_pause_back(self):
        """Read later, but given before the plan was used up."""
        def world(paused=None):
            w = World()
            w.cache = cache
            for n, a in (("birchbox", "b" * 16), ("oakbox", "a" * 16), ("elmbox", "b" * 16)):
                w.said[n]["sign_ins"]["claudeAgent"].update(allowance=a, seen={"at": 990, "ok": True, "offers": True})
            w.said["oakbox"]["sign_ins"]["claudeAgent"]["paused"] = paused
            w.data["elmbox"] = None
            return w
        cache = {}
        self.assertEqual(self.to(world(), now=1000.0, text=block() + "a"), "oakbox")                      # there is room, and that is kept
        out = {"until": 5000, "at": 1003, "all": True}
        self.assertEqual(self.to(world(out), now=1005.0, text=block(tools="node") + "b"), "birchbox")      # another question hears of the pause
        self.assertEqual(self.to(world(out), now=1010.0, text=block() + "c"), "birchbox")                  # the first answer is read again
        self.assertEqual(self.to(world(), now=1030.0, text=block(tools="node >=1") + "d"), "oakbox")       # said later: it is over
        self.assertEqual({e["until"] for e in self.state["heard"]}, {0})

    def test_one_observation_is_kept_and_an_older_one_revives_nothing(self):
        def seen(at, until, **kw):
            return {"machine": "oakbox", "key": "k", "sid": "s", "driver": "codex", "allowance": "", "model": "", "until": until, "at": 5, "seen": at, **kw}
        rnd = random.Random(3)
        for last in (seen(300, 0), seen(300, 2000), seen(300, 9000)):
            every = [seen(100, 9000), seen(200, 0), seen(250, 5000), last]
            for _ in range(10):                              # in whichever order they are read, and read again later
                rnd.shuffle(every)
                kept = []
                for e in [*every, *every]:
                    kept = c.newest(kept, [e], 1000)
                self.assertEqual(kept, [last])
            self.assertEqual(c.newest(kept, every, 3000), [last])        # over by itself: an older, longer one doesn't come back
        self.assertEqual(len(c.newest([], [seen(1, 0), seen(1, 0, model="m"), seen(1, 0, key="l"), seen(1, 0, machine="elmbox"), {"seen": 1}, 7], 1000)), 4)

    def test_a_later_all_clear_beats_an_older_pause_that_is_read_again(self):
        def world(paused=None, refused=""):
            w = World()
            w.cache = cache
            w.data["elmbox"] = None
            w.said["birchbox"]["sign_ins"]["claudeAgent"]["allowance"], w.said["oakbox"]["sign_ins"]["claudeAgent"]["allowance"] = "b" * 16, "a" * 16
            w.said["oakbox"]["sign_ins"]["claudeAgent"].update(paused=paused, plan=plan(0.9, 90000, refused=refused, until=5000 if refused else 0))
            return w
        for kw in (dict(paused={"until": 5000, "at": 900, "all": True}), dict(refused="out")):
            self.again()
            cache = {}
            self.assertEqual(self.to(world(**kw), text=block() + "a"), "birchbox")
            self.assertEqual(self.to(world(), now=1005.0, text=block(tools="node") + "b"), "oakbox")       # another question: there is room again
            self.assertEqual(self.to(world(), now=1010.0, text=block() + "c"), "oakbox", kw)              # the first answer, still kept
        self.again()                                         # a _route-info from before says it as well
        cache = {}
        w = world()
        w.info["oakbox"].update(ts=900.0, paused=[{"sign_in": p.sign_key("claudeAgent"), "allowance": "a" * 16, "scope": "account", "for": "",
                                                   "until": 5000, "at": 890}])
        self.assertEqual(self.to(w, text=block() + "a"), "oakbox")
        w.data["oakbox"], w.data["elmbox"], w.data["birchbox"] = None, base.box(24), base.box(8, load1=8, load5=8)
        w.said["elmbox"]["sign_ins"]["claudeAgent"]["allowance"] = "a" * 16
        self.assertEqual(self.to(w, now=1100.0, text=block() + "b"), "elmbox")       # silent now, and still the later word counts

    def test_a_pause_from_the_background_beats_an_older_answer(self):
        w, cache = World(), {}
        for n, a in (("birchbox", "b" * 16), ("oakbox", "a" * 16), ("elmbox", "a" * 16)):
            w.said[n]["sign_ins"]["claudeAgent"]["allowance"] = a
        w.cache = cache
        self.assertEqual(self.to(w, text=block() + "a"), "oakbox")
        w.info["elmbox"].update(ts=1005.0, paused=[{"sign_in": "x", "allowance": "a" * 16, "scope": "account", "for": "", "until": 5000, "at": 1003}])
        self.assertEqual(self.to(w, now=1010.0, text=block() + "b"), "birchbox")

    def test_a_pause_a_machine_reported_in_the_background_counts_too(self):
        w = World()
        for n, a in (("birchbox", "b" * 16), ("oakbox", "a" * 16)):
            w.said[n]["sign_ins"]["claudeAgent"]["allowance"] = a
        w.data["elmbox"] = None
        w.info["elmbox"]["paused"] = [{"sign_in": "x", "allowance": "a" * 16, "scope": "account", "for": "", "until": 5000, "at": 900}, 7]
        self.assertEqual(self.to(w), "birchbox")

    def test_a_sign_in_named_in_the_block_is_binding(self):
        """Also on this machine, and also when the task has to stay here."""
        import sbrouterusage
        w = World(cfg={"ROUTER": "1"})
        w.th["model"] = {"instanceId": "work", "model": "big-model"}
        w.logins = lambda: {"work": "claudeAgent", "spare": "claudeAgent"}
        subs = {}
        for d in w.said.values():
            d["sign_ins"] = {"work": sign_in(plan=plan(0.2, 90000), allowance="a" * 16), "spare": sign_in(plan=plan(1.0, 90000), allowance="b" * 16)}
        for sid, left in (("work", 0.2), ("spare", 1.0)):
            subs[sid] = {"id": sid, "driver": "claudeAgent", "billing": "subscription", "windows": [
                {"kind": "week", "left": left, "resets_at": 90000, "read_at": 990}]}
        sbrouterusage.save_state(w.home, {"subs": subs})
        with mock.patch.object(p, "ready_logins", return_value={"work": "claudeAgent", "spare": "claudeAgent"}):
            for text, sid in ((block(), "spare"), (block(provider="work"), "work"), (block(provider="claude"), "spare")):
                for stays in ("", " Run it on this machine"):
                    self.again()
                    _, out = self.go(w, text=text + stays)
                    want = None if stays and "provider" in text else sid
                    self.assertEqual((out["updatedInput"].get("target") or {}).get("providerInstanceId"), want, (text, stays))

    def test_two_machines_on_one_plan_and_a_third_on_another_while_it_is_used_up(self):
        """Hosts on allowance A are out, the one on B fills up, and commands run everywhere all the while."""
        w = World()
        for n, a in (("birchbox", "a" * 16), ("oakbox", "a" * 16), ("elmbox", "b" * 16)):
            w.said[n]["sign_ins"]["claudeAgent"]["allowance"] = a
            w.said[n]["sign_ins"]["codex"] = sign_in("codex")
        w.said["oakbox"]["sign_ins"]["claudeAgent"]["paused"] = {"until": 5000, "at": 900}
        e, _ = self.go(w)
        self.assertEqual(e["to"], "elmbox")
        for n in ("oakbox", "birchbox"):                     # what oakbox reports counts here as well
            self.assertIn("used up", e["rejected"][n])
        self.assertEqual(self.to(w, text=block(provider="codex") + "x", target={"providerInstanceId": "codex", "model": "other"}), "oakbox")
        w.data["elmbox"].update(load1=30, load5=30)          # full
        e, out = self.go(w, text=block() + "b")
        self.assertEqual((e["to"], out["permissionDecision"]), ("", "deny"))
        for n in w.said:
            self.assertEqual(c.judge(c.needs(shell=True), {"name": n, "answer": w.said[n]}, 1000)["state"], "ok")
        w.said["oakbox"]["sign_ins"]["claudeAgent"]["paused"] = None         # looked again after the reset
        self.assertEqual(self.to(w, now=1100.0, text=block() + "c"), "oakbox")

    def test_the_router_may_take_another_sign_in_but_never_a_forbidden_one(self):
        w = World(cfg={"ROUTER": "1"})
        for d in w.said.values():
            d["sign_ins"]["second"] = sign_in(allowance="b" * 16)
            d["sign_ins"]["claudeAgent"]["allowance"] = "c" * 16
        first = w.said["oakbox"]["sign_ins"]["claudeAgent"]
        first["paused"] = {"until": 5000, "at": 900}
        first["allowance"] = "a" * 16
        e, out = self.go(w)
        self.assertEqual((e["to"], out["updatedInput"]["target"]["providerInstanceId"]), ("oakbox", "second"))
        self.assertNotEqual(self.to(w, text=block() + "b", target={"providerInstanceId": "claudeAgent"}, now=1050.0), "oakbox")
        w.said["oakbox"]["sign_ins"]["second"]["never"] = True
        e, out = self.go(w, text=block() + "c", now=1100.0)
        self.assertEqual(e["to"], "elmbox")

    # ---- updates to the parent

    def test_updates_to_the_parent_need_a_way_back(self):
        w = World()
        w.th["id"] = "t-parent"
        w.info["elmbox"].update(tell=True, env="e-elm")
        ask = block() + "Send progress to me with t3_thread_send"
        with mock.patch("sbtell.note", return_value=" tell-note"):
            e, out = self.go(w, text=ask)
        self.assertEqual(e["to"], "elmbox")
        self.assertIn("can't send updates", e["rejected"]["oakbox"])
        self.assertIn(" tell-note", out["updatedInput"]["task"])
        with mock.patch("sbtell.note", side_effect=OSError):       # no address, no move, and it counts once
            e, _ = self.go(w, text=ask + " soon")
        self.assertEqual((e["to"], [x["to"] for x in self.state["sent"]], [x["to"] for x in self.rows()]),
                         ("birchbox", ["elmbox", "birchbox"], ["elmbox", "birchbox"]))

    # ---- the launch tool, the dry run, the report

    def test_a_thread_launch(self):
        ws = {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True}
        e, out = self.go(World(), tool="t3_thread_launch", text=block(project=SHOP, commit=SHA, isolation="worktree"), workspaceStrategy=ws)
        got = out["updatedInput"]
        self.assertEqual((e["to"], got["environmentId"], got["projectId"]), ("oakbox", "e-oak", "p-oak"))
        self.assertIn(SHA, got["message"].split("```")[-1])
        self.assertIn(st.note(e["start"]), got["message"])

    def dry(self, w, **kw):
        """(where it goes, what the comparison logs)."""
        e, out = self.go(w, **kw)
        self.assertEqual((w.asks, self.rows()), ([], []))
        p.with_state(w.home)(lambda s: s.update(self.state))
        before = p.with_state(w.home)(lambda s: json.loads(json.dumps(s)))
        with mock.patch.object(p.time, "time", return_value=1001.0):
            p.route_compare(w, json.loads(json.dumps({"ask": e["compare"], "to": e["to"], "ts": 1000.0})))
        self.assertEqual(p.with_state(w.home)(lambda s: json.loads(json.dumps(s))), before)
        return e, p.read_log(w.home)[-1]

    def test_the_dry_run_only_watches(self):
        w = World(dry=True)
        w.said["oakbox"]["sign_ins"] = {}
        e, row = self.dry(w)
        self.assertEqual((e["to"], row["tool"], row["real"], row["would"], row["to"]), ("oakbox", "compare", "oakbox", "elmbox", ""))
        self.assertIn("ms", row)
        for private in ("Cart", "Fix the cart", SHA, SHOP):
            self.assertNotIn(private, json.dumps(row))
        self.assertEqual(p.needs_week([row], [], 1002.0)["differ"], 1)

    def test_the_dry_run_places_as_if_the_block_were_plain_text(self):
        """A machine named in the block ties the start here, as every other word does."""
        text = block(project="github.com/ada/oakbox")
        e, out = self.go(World(dry=True), text=text)
        self.assertEqual((e["to"], out), ("birchbox", None))
        self.assertIn("names oakbox", e["why"])

    def test_the_dry_run_judges_like_the_real_thing(self):
        for kw, why in ((dict(text=block(project="github.com/ada/other")), "another project"), (dict(text=block(commit="main")), "can't be read"),
                        (dict(text=block(model="m")), "another model")):
            self.again()
            _, row = self.dry(World(dry=True), **kw)
            self.assertEqual(row["would"], "")
            self.assertIn(why, row["why"])
        self.again()
        w = World(dry=True, facts=lambda ref: {"url": base.URL, "sha": SHA, "branch": "main", "tip": True} if ref == "HEAD" else None)
        w.said["oakbox"]["commit"] = False
        self.assertEqual(self.dry(w, text=block(commit=OTHER))[1]["would"], "elmbox")

    def test_explain(self):
        w = World()
        w.said["oakbox"]["tools"], w.mute = {"node": {"installed": False}}, {"elmbox"}
        w.data["oakbox"].update(agents=7, person=True)
        with mock.patch.object(p.time, "time", return_value=1000.0):
            d = p.explain(w, c.needs(tools=["node >=22"], provider="claude", model="m"), base.ROOT)
            w.links, w.said["oakbox"]["project"] = {}, ""    # a command needs no T3 there
            shell = p.explain(w, c.needs(shell=True), base.ROOT)
        self.assertEqual({m["name"]: m["state"] for m in d["machines"]}, {"birchbox": "eligible", "oakbox": "refused", "elmbox": "unknown"})
        self.assertEqual((d["to"], d["summary"]), ("birchbox", {"eligible": 1, "refused": 1, "unknown": 1}))
        self.assertEqual(shell["to"], "oakbox")
        text = c.explain_text(d)
        for want in ("node isn't installed", "it didn't say what it has", "1 can run it, 1 can't, 1 not known", "It would start on birchbox"):
            self.assertIn(want, text)
        self.assertFalse({"agents", "person"} & set(json.dumps(d).replace('"', " ").split()))
        self.assertEqual(self.rows(), [])

    def test_the_options(self):
        with tempfile.NamedTemporaryFile("w+") as f:
            f.write(block(tools="node >=22"))
            f.flush()
            n = p.needs_from(argparse.Namespace(needs=f.name, shell=True))
        self.assertEqual((n["tools"], n["shell"]), ([{"name": "node", "spec": ">=22"}], True))


class Answer(unittest.TestCase):
    """What a machine says about itself."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        self.bin = os.path.join(self.home, ".local", "bin")
        os.makedirs(self.bin)
        self.enterContext(mock.patch.dict(os.environ, {"T3CODE_HOME": os.path.join(self.home, ".t3")}))
        self.q = c.clean_question(c.question(c.needs(tools=["sh"])))

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)

    def test_programs(self):
        env = p.tool_env(self.home)
        for name, body, version in (("ffmpeg", '[ "$1" = -version ] && echo "ffmpeg version 7.1 Copyright (c) 2000-2024"', "7.1"), ("treetool", "echo treetool v2.3.4", "2.3.4"), ("treefail", "echo treefail v2.3.4; exit 3", ""),
                                    ("treestuck", "sleep 60 & echo 1.2.3; sleep 60", ""), ("treeloud", "echo treeloud 1.2.3; yes", "")):
            self.tool(name, body)
            t = time.monotonic()
            with mock.patch.object(p, "TOOL_WAIT", 1.0):
                self.assertEqual(p.tool_fact(name, True, env), {"installed": True, "version": version}, name)
            self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(p.tool_fact("treetool", False, env), {"installed": True})
        self.assertEqual(p.tool_fact("treenone", True, env), {"installed": False})
        shim = os.path.join(self.home, "sharedbox-route-shim")
        open(shim, "w").close()
        os.chmod(shim, 0o755)
        os.symlink(shim, os.path.join(self.bin, "treeshim"))
        self.assertEqual(p.tool_fact("treeshim", True, env), {"installed": False})      # what it stands for isn't there
        self.assertEqual(env["PATH"].split(":")[-2:], ["/usr/bin", "/bin"])

    def test_a_commit_in_a_real_repository(self):
        def git(*a):
            return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.net", *a], cwd=self.home, check=True,
                                  capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "one")
        self.assertIs(p.has_commit(self.home, git("rev-parse", "HEAD")), True)
        self.assertIs(p.has_commit(self.home, OTHER), False)
        self.assertIsNone(p.has_commit(self.home, OTHER, git=lambda *a, **k: (124, "", "")))

    def database(self, **projects):
        os.makedirs(os.path.join(self.home, ".t3", "userdata"))
        con = sqlite3.connect(os.path.join(self.home, ".t3", "userdata", "statev2.sqlite"))
        con.execute("CREATE TABLE projection_projects (project_id, workspace_root, deleted_at, archived_at)")
        con.execute("CREATE TABLE orchestration_v2_projection_messages (thread_id, role, created_at, payload_json)")
        for name, url in projects.items():
            root = os.path.join(self.home, "secret-" + name)
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "-C", root, "config", "remote.origin.url", url], check=True)
            con.execute("INSERT INTO projection_projects VALUES (?, ?, NULL, NULL)", ("p-" + name, root))
        return con

    def test_a_start_that_arrived(self):
        self.assertIsNone(p.started_here(self.home, "th-" + "0" * 16))
        r = p.check_report(self.home, self.q)                # no T3 yet: a command can run here all the same
        self.assertEqual(c.judge(c.needs(tools=["sh"], shell=True), {"name": "oakbox", "answer": c.clean_answer(r, self.q, time.time())}, 1)["state"], "ok")
        con, start = self.database(), st.new_id()
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('t-1', 'user', ?, ?)",
                    (time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), json.dumps({"text": "x" + st.note(start)})))
        con.commit()
        con.close()
        self.assertEqual(p.check_report(self.home, {**self.q, "start": start}), {"v": 1, "started": "t-1"})
        self.assertEqual(p.started_here(self.home, "th-" + "0" * 16), "")

    def test_it_says_nothing_that_wasnt_asked(self):
        import sbrouterusage
        con = self.database(shop="https://github.com/ada/shop", diary="https://github.com/ada/diary")
        con.commit()
        con.close()
        sbrouterusage.save_state(self.home, {"subs": {"claudeAgent": {"id": "claudeAgent", "driver": "claudeAgent", "label": "ada@example.net", "windows": []},
                                                      "work-ada": {"id": "work-ada", "driver": "codex", "label": "ada@example.net"}},
                                             "prefs": {"claudeAgent": "never"}})
        ready = {"claudeAgent": "claudeAgent", "work-ada": "codex"}
        with mock.patch.object(p, "ready_logins", return_value=ready), mock.patch.object(sbrouterusage, "router_enabled", return_value=True), \
                mock.patch.object(p, "provider_checks", return_value={"claudeAgent": {"at": 1.0, "ok": True, "models": ["m", "secret-model"]}}):
            asked = p.check_report(self.home, c.clean_question(c.question(c.needs(project=SHOP, commit=SHA), "claudeAgent", "claudeAgent", "m")))
            nothing = p.check_report(self.home, c.clean_question({"v": 1}))
        self.assertEqual((asked["project"], asked["commit"], asked["sign_ins"]["claudeAgent"]["never"]), ("p-shop", False, True))
        self.assertEqual(asked["sign_ins"]["claudeAgent"]["seen"]["offers"], True)
        for private in ("diary", self.home, "secret", "example.net", "work-ada", "label"):
            self.assertNotIn(private, json.dumps([asked, nothing]))
        self.assertEqual((nothing["project"], nothing["scratch"], nothing["tools"], nothing["sign_ins"], nothing["programs"]), ("", "", {}, {}, {}))

    def test_odd_answers_to_whether_it_started_are_no_answer(self):
        w = p.World(mock.Mock(boxes=lambda cfg: {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}), {}, "ada", self.home)
        w.here, w.dest = lambda: "birchbox", lambda n: n
        for said, want in (({"v": 1, "started": ""}, ""), ({"v": 1, "started": "t-1"}, "t-1"), ({"v": 1, "started": False}, None), ({"v": 1, "started": []}, None),
                           ({"v": 1, "started": "a b"}, None), ({"v": 1}, None), ({"v": 1, "started": None}, None), ([], None), ("x", None)):
            with mock.patch.object(p.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(said), "")):
                self.assertEqual(w.started("oakbox", "th-" + "0" * 16), want, said)
        self.assertIsNone(w.started("laptop", "th-" + "0" * 16))
        for r in (subprocess.CompletedProcess([], 2, "", "invalid choice"), subprocess.CompletedProcess([], 0, "[" * 9999, "")):     # an older one
            with mock.patch.object(p.subprocess, "run", return_value=r):
                self.assertIsNone(w.started("oakbox", "th-" + "0" * 16))
                self.assertEqual(w.check(["oakbox"], self.q), {"oakbox": None})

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
