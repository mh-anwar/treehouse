"""Session placement (lib/sbplace.py): where a new thread or delegate starts, the rewritten call, what keeps work here,
and that no failure ever stops a start. Stdlib only, no network, SSH or T3:
    python3 -m unittest tests.test_place -v"""

import io
import json
import multiprocessing
import os
from pathlib import Path
import re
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
import sbplace as p  # noqa: E402

GB = 1 << 30
SHA, URL = "a" * 40, "https://github.com/ada/shop"
ROOT, TREE = "/home/ada/shop", "/home/ada/.t3/worktrees/shop/t1"


def box(ncpu, **kw):
    return {"ncpu": ncpu, "load1": 0.3, "load5": 0.3, "level": "calm", "mem": 20, "agents": 1, "psi_mem": 0,
            "mem_total_b": 64 * GB, "mem_avail_b": 50 * GB, **kw}


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except OSError:
        return default


class FakeWorld:
    """Birchbox: 8 cores, calm, someone on it. Oakbox: 24 cores, idle. Elmbox: 12 cores, idle."""
    home, cfg = "/home/ada", {}

    def __init__(self, **kw):
        self.boxes = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}
        self.data = {"birchbox": box(8, person=True), "oakbox": box(24), "elmbox": box(12)}
        self.links = {"oakbox": "e-oak", "elmbox": "e-elm"}
        info = {"projects": {"github.com/ada/shop": "p-%s"}, "scratch": "s-%s", "ready": {"claudeAgent": "claudeAgent"},
                "back": "ada@birchbox"}
        self.info = {n: json.loads(json.dumps(info).replace("%s", n[:3])) for n in self.links}
        self.th = {"project": "p-here", "root": ROOT, "worktree": TREE, "runtime": "full-access", "interaction": "default",
                   "model": {"instanceId": "claudeAgent", "model": "big-model", "options": [{"id": "effort", "value": "high"}]}}
        self.facts = {"url": URL, "sha": SHA, "branch": "main", "tip": True}
        self.env_needs, self.offered, self.services, self.bills = "", [], None, {}
        self.ties, self.is_warm, self.hot, self.jobs, self.asked = "", False, False, [], []
        self.pauses, self.note, self.work, self.start = {}, "", None, ""
        self.book = p.sbstarts.Ledger(tempfile.mkdtemp(dir=sbtestenv.TMP))
        self.__dict__.update(kw)

    def here(self): return "birchbox"
    def here_ids(self): return {"e-birch", "e-birch-site"}
    def thread(self, session): return self.th
    def project_root(self, pid): return ROOT
    def struggling(self): return self.hot
    def speeds(self): return {}
    def envs(self, wait=True): return self.links
    def infos(self, names, wait=True): return {n: self.info[n] for n in names if n in self.info}
    def background(self, *a, stdin=None): self.jobs.append((a, stdin))
    def dest(self, name): return name
    def checkout_ties(self, root, services=True): return self.ties or (self.env_needs if services else "")
    def workspace(self, tree, root): return self.services
    def only_here(self, root, rel, sha): return "which isn't committed" if rel == "notes.md" else ""
    def private(self, root, text): return ""
    def local_env(self, root): return self.env_needs
    def billing(self): return self.bills
    def offer(self, root, sha, old=()): self.offered.append((root, sha, old))
    def origin_key(self, root): return "github.com/ada/shop" if root == ROOT else ""
    def is_dir(self, path): return True
    def warm(self, root): return self.is_warm
    def empty(self, path): return True
    def dry_run(self): return False
    def later(self, fn, default):
        take = p.later(fn, default)
        return lambda wait: take(5)
    def ledger(self): return self.book
    def started(self, name, start): return ""
    def logins(self): return {"claudeAgent": "claudeAgent"}
    def left(self): return 6.0
    def paused(self, instance, model, now): return self.pauses.get(instance)
    def start_note(self, thread, instance, model, now): return self.note and f"{self.note}:{thread}:{instance}:{model}"

    def numbers(self, here, skip):
        self.asked.append(skip)
        return [{"name": n, "data": self.data.get(n)} for n in self.boxes if n not in skip]

    def git_facts(self, root, ref="HEAD"):
        return self.facts(ref) if callable(self.facts) else self.facts


class Place(unittest.TestCase):
    def setUp(self):
        self.state, self.log, self.call, self.book = {}, [], {}, p.sbstarts.Ledger(tempfile.mkdtemp(dir=sbtestenv.TMP))

    def go(self, w=None, tool="delegate_task", session="s1", now=1000.0, mode="bypassPermissions", **inp):
        if tool == "delegate_task":
            inp = {"task": "Fix the cart", "isolation": "worktree", **inp}
        elif tool == "t3_thread_launch":
            inp = {"title": "Cart", "message": "Fix the cart", **inp}
        ev = {"session_id": session, "tool_name": "mcp__t3-code__" + tool, "tool_input": inp, "permission_mode": mode}
        ev.update(self.call)
        w = w or FakeWorld()
        w.book = self.book
        entry, out = p.place(ev, w, lambda fn: fn(self.state), now)
        if entry:
            self.log.append(entry)
        return entry, out

    def stays(self, why, w=None, **kw):
        e, out = self.go(w, **kw)
        self.assertIsNone(out, e)
        self.assertEqual(e["to"], "birchbox")
        self.assertIn(why, e["why"])

    # ---- where

    def verified(self):
        w = FakeWorld()
        for n in w.info:
            w.info[n]["providers"] = {"claudeAgent": {"at": 990, "ok": True, "models": ["big-model", "m"]}}
            w.info[n]["billing"] = {"claudeAgent": "subscription"}
        return w

    def test_choose_a_worker_that_can_run_the_model(self):
        for i, problem in enumerate(({"models": ["m"]}, {"ok": False}, {"at": 1000 - p.PROVIDER_MAX}, {"at": 99999})):
            self.state.clear()
            w = self.verified()
            w.info["oakbox"]["providers"]["claudeAgent"].update(problem)
            entry, out = self.go(w, target={"model": "big-model"}, task=str(i))
            self.assertEqual(entry["to"], "elmbox")
            self.assertEqual(out["updatedInput"]["target"]["model"], "big-model")
            self.assertEqual(set(entry["rejected"]), {"oakbox"})
        w = self.verified()
        self.state.clear()
        w.info["oakbox"]["providers"]["claudeAgent"]["models"] = ["m"]
        self.assertEqual(self.go(w, task="inherited")[0]["to"], "elmbox")
        self.assertEqual(self.go(w, task="other model", target={"model": "m"})[0]["to"], "oakbox")

    def test_worker_links_and_refusals_recover_without_blocking_other_models(self):
        w = self.verified()
        w.info["oakbox"]["router"] = {"claudeAgent": {"refusal_state": {"out": [
            {"scope": "model", "model": "big-model", "until": 1050, "reason": "private reason"}]}}}
        entry, _ = self.go(w)
        self.assertEqual(entry["to"], "elmbox")
        self.assertNotIn("private reason", json.dumps(entry))
        self.assertEqual(self.go(w, task="a", target={"model": "m"})[0]["to"], "oakbox")
        self.assertEqual(self.go(w, task="b", now=1060)[0]["to"], "oakbox")
        w.info["oakbox"]["env"] = "replaced"
        w.info["elmbox"]["ts"] = 100
        self.stays("no compatible worker", w, task="c")
        self.assertIn("link changed", self.log[-1]["rejected"]["oakbox"])
        self.assertIn("refreshed", self.log[-1]["rejected"]["elmbox"])

    def test_a_used_up_plan_on_a_worker_rules_out_only_that_sign_in_and_model(self):
        w = self.verified()
        w.info["oakbox"]["paused"] = [{"instance": "claudeAgent", "scope": "model", "model": "big-model", "until": 2000, "at": 900, "label": "Plan"}]
        e, _ = self.go(w)
        self.assertEqual((e["to"], e["rejected"]), ("elmbox", {"oakbox": "the plan or model is used up"}))
        self.assertEqual(self.go(w, task="b", target={"model": "m"})[0]["to"], "oakbox")
        self.assertEqual(self.go(w, task="c", now=2001.0)[0]["to"], "oakbox")

    def test_every_start_carries_the_note_about_limits(self):
        w = FakeWorld(note="limit")
        w.th["id"] = "t-1"
        e, out = self.go(w)
        self.assertTrue(out["additionalContext"].endswith("limit:t-1::big-model"))          # there: not this machine's sign-in
        self.assertIn("oakbox", out["additionalContext"])
        _, out = self.go(w, task="Run it on this machine")
        self.assertEqual(out, {"additionalContext": "limit:t-1:claudeAgent:big-model"})
        _, out = self.go(w, target={"environmentId": "e-elm"})
        self.assertEqual(out, {"additionalContext": "limit:t-1::big-model"})
        _, out = self.go(w, tool="create_threads", threads=[{"prompt": "a"}])
        self.assertNotIn("additionalContext", out)                                          # refused: nothing starts
        w.start_note = mock.Mock(side_effect=OSError)
        self.assertIsNone(self.go(w, task="Run it on this machine")[1])

    def test_the_router_here_leaves_a_used_up_plan(self):
        import sbrouterusage
        w = FakeWorld(pauses={"claudeAgent": {"until": 9000, "why": "x"}}, home=tempfile.mkdtemp(dir=sbtestenv.TMP), cfg={"ROUTER": "1"})
        subs = {sid: {"id": sid, "driver": "claudeAgent", "billing": "subscription", "windows": [
            {"kind": "week", "left": left, "resets_at": 90000, "read_at": 990}]} for sid, left in (("claudeAgent", 0.9), ("second", 0.4))}
        sbrouterusage.save_state(w.home, {"subs": subs})
        with mock.patch.object(p, "ready_logins", return_value={"claudeAgent": "claudeAgent", "second": "claudeAgent"}):
            e, out = self.go(w, task="Run it on this machine")
        self.assertEqual((e["to"], out["updatedInput"]["target"]["providerInstanceId"]), ("birchbox", "second"))

    def test_old_peer_can_inherit_but_cannot_verify_an_explicit_model(self):
        self.stays("no recent sign-in check", FakeWorld(), target={"model": "big-model"})
        self.assertEqual(self.go(task="another")[0]["to"], "oakbox")

    def auto_world(self):
        w = self.verified()
        w.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        w.cfg = {"ROUTER": "1"}
        w.signs = {n: {"claudeAgent": {"driver": "claudeAgent", "billing": "subscription", "never": False,
                                      "allowance": "a" * 16}} for n in w.boxes}
        w.check = lambda names, q, wait: {n: {"v": 1, "sign_ins": w.signs[n]} for n in names}
        return w

    def test_auto_rechecks_an_inherited_sign_in_and_binds_it(self):
        w = self.auto_world()
        w.signs["oakbox"]["claudeAgent"]["allowance"] = "b" * 16
        e, out = self.go(w)
        self.assertEqual(e["to"], "elmbox")
        self.assertEqual(out["updatedInput"]["target"]["providerInstanceId"], "claudeAgent")
        self.assertNotIn("b" * 16, json.dumps([e, out]))
        del w.signs["elmbox"]["claudeAgent"]["allowance"]
        self.stays("same account", w, task="second")
        w.signs["oakbox"]["claudeAgent"]["allowance"] = "a" * 16
        self.assertEqual(self.go(w, task="third")[0]["to"], "oakbox")

    def test_router_does_not_substitute_an_incompatible_provider(self):
        w = self.auto_world()
        for signs in w.signs.values():
            signs["second"] = {**signs["claudeAgent"], "allowance": "c" * 16}
        for info in w.info.values():
            info["ready"]["second"] = "claudeAgent"
            info["billing"]["second"] = "subscription"
            info["providers"]["second"] = {"at": 990, "ok": True, "models": ["m"]}
            info["router"] = {sid: {"id": sid, "driver": "claudeAgent", "billing": "subscription",
                                     "windows": [{"kind": "week", "left": left, "resets_at": 5000}]}
                              for sid, left in (("second", 1.0), ("claudeAgent", 0.4))}
        e, out = self.go(w)
        self.assertEqual(e["to"], "oakbox")
        self.assertEqual(out["updatedInput"]["target"]["providerInstanceId"], "claudeAgent")
        w.info["oakbox"]["providers"]["second"]["models"].append("big-model")
        w.signs["oakbox"]["second"]["allowance"] = "d" * 16
        self.assertEqual(self.go(w, task="next")[1]["updatedInput"]["target"]["providerInstanceId"], "claudeAgent")

    def test_poor_links_and_low_space_lose_even_when_here_is_full(self):
        for trouble in (dict(link={"kind": "wifi", "at": 990, "dbm": -80}), dict(reply_ms=350),
                        dict(link={"kind": "wired", "at": 500}), dict(disk_free_b=2 * GB)):
            self.state.clear()
            w = FakeWorld(hot=True)
            w.data["oakbox"].update(trouble)
            e, _ = self.go(w)
            self.assertEqual(e["to"], "elmbox")
            self.assertIn("oakbox", e["rejected"])
        w = FakeWorld(hot=True)
        w.data["birchbox"]["link"] = {"kind": "wifi", "at": 995, "dbm": -79}
        self.assertEqual(self.go(w, task="bad source")[0]["to"], "birchbox")

    def test_ordinary_work_can_use_wifi_but_a_project_copy_or_database_cannot(self):
        w = FakeWorld()
        w.data["oakbox"].update(wifi=True, ncpu=40)
        self.assertEqual(self.go(w)[0]["to"], "oakbox")
        w.info["oakbox"]["projects"] = {}
        self.assertEqual(self.go(w, task="missing")[0]["to"], "elmbox")
        self.assertFalse(w.jobs)
        w = self.services(ready=("oakbox", "elmbox"))
        w.data["oakbox"].update(wifi=True, ncpu=40)
        self.assertEqual(self.go(w, task="database")[0]["to"], "elmbox")

    def test_two_starts_on_a_calm_small_machine_go_to_the_idle_big_one(self):
        """The incident this exists for: 8 calm cores took both sessions while 24 sat idle."""
        self.assertEqual([self.go(task=f"job {i}")[0]["to"] for i in range(2)], ["oakbox", "oakbox"])

    def test_many_starts_in_a_row_spread(self):
        to = [self.go(task=f"job {i}", now=1000.0 + i)[0]["to"] for i in range(24)]
        self.assertEqual(set(to), {"oakbox", "elmbox", "birchbox"})
        self.assertGreater(to.count("oakbox"), to.count("elmbox"))
        self.assertGreater(to.count("elmbox"), to.count("birchbox"))

    def services(self, ready=("oakbox",), **kw):
        """A project with its own database, which `ready` machines have rehearsed."""
        needs = p.sbworkspace.check_recipe({"up": "db up", "env": "db env", "down": "db down", "memory_gb": 3, "stay": ["merge pass"]})
        w = FakeWorld(services=needs, env_needs="its .env.local points at a service on this machine", **kw)
        for n in ready:
            w.info[n]["workspaces"] = {"github.com/ada/shop": {"recipe": p.sbworkspace.recipe_id(needs), "contents": "x", "ts": 1}}
        return w

    def test_work_that_needs_a_database_goes_where_one_can_run(self):
        w = self.services()
        e, out = self.go(w)
        self.assertEqual(e["to"], "oakbox")
        self.assertIn("box workspace env", out["updatedInput"]["task"])
        self.assertIn('this only works on birchbox', out["updatedInput"]["task"])
        jobs = {a[0]: json.loads(stdin) for a, stdin in w.jobs}
        self.assertEqual(jobs["_workspace-go"], {"root": ROOT, "tree": TREE, "sha": SHA})
        self.assertIn("_workspace-prepare", jobs)

    def test_a_machine_that_has_not_rehearsed_it_gets_nothing_and_is_asked_once(self):
        w = self.services(ready=())
        self.stays("ready to run its database", w)
        self.stays("ready to run its database", w, task="two")
        self.assertEqual([a for a, _ in w.jobs], [("_workspace-prepare",)])
        w = self.services()
        w.services = {**w.services, "memory_gb": 4}       # rehearsed with other settings
        self.stays("ready to run its database", w)

    def test_memory_for_the_database_and_app_counts_starts_on_their_way(self):
        w = self.services(hot=True)
        w.data["oakbox"]["mem_avail_b"] = 13 * GB          # 6.4 are kept free: room for two of 3
        self.assertEqual([self.go(w, task=f"job {i}")[0]["to"] for i in range(3)], ["oakbox", "oakbox", "birchbox"])

    def test_a_task_the_project_keeps_at_home_stays(self):
        self.stays("the task mentions merge pass", self.services(), task="Do the merge pass")

    def test_reviews_only_read_so_they_need_no_database(self):
        self.assertEqual(self.go(self.services(ready=()), role="review")[0]["to"], "oakbox")

    def test_starts_at_the_same_moment_see_each_other(self):
        """Twenty hooks at once, each its own process: none may decide on numbers another one has already used."""
        home, ctx = tempfile.mkdtemp(dir=sbtestenv.TMP), multiprocessing.get_context("fork")
        gate, q = ctx.Barrier(20), ctx.Queue()

        def one(i):
            w = FakeWorld()
            numbers = w.numbers
            w.numbers = lambda *a: (gate.wait(20), numbers(*a))[1]     # everyone has asked before anyone decides
            ev = {"session_id": f"s{i}", "tool_name": "mcp__t3-code__delegate_task",
                  "tool_input": {"task": f"job {i}", "isolation": "worktree"}}
            q.put(p.place(ev, w, p.with_state(home), time.time())[0]["to"])
        ps = [ctx.Process(target=one, args=(i,)) for i in range(20)]
        for x in ps:
            x.start()
        to = [q.get(timeout=30) for _ in ps]
        for x in ps:
            x.join()
        self.assertLess(to.count("oakbox"), 18, to)
        self.assertGreater(to.count("elmbox"), 2, to)
        self.assertEqual(sum(p.pending(p.sent(home), time.time()).values()), 20)

    def test_starts_that_stay_are_counted_once_too(self):
        self.go(isolation="shared")
        self.go(FakeWorld(data={"birchbox": box(24), "oakbox": None, "elmbox": None}), task="b")
        self.go(target={"environmentId": "e-elm"}, task="c")
        self.assertEqual(p.pending(self.state["sent"], 1000.0), {"birchbox": 2.0, "elmbox": 1.0})

    def test_starts_fade_from_the_count(self):
        log = [{"ts": 0, "to": "oakbox"}, {"ts": 0, "to": "oakbox", "n": 3}, {"ts": 0, "to": ""}]
        self.assertEqual(p.pending(log, 100), {"oakbox": 4.0})
        self.assertAlmostEqual(p.pending(log, 390)["oakbox"], 2.0)
        self.assertEqual(p.pending(log, 700), {})
        self.assertEqual(p.pending(log, -5), {"oakbox": 4.0})        # decided by a hook that began a little later

    def test_stays_when_here_is_the_roomy_one_or_the_others_cant(self):
        self.stays("birchbox has room", FakeWorld(data={"birchbox": box(24), "oakbox": box(8), "elmbox": box(12)}))
        self.stays("birchbox has room", FakeWorld(data={"birchbox": box(8), "oakbox": None, "elmbox": None}))
        self.assertIn("oakbox", self.state["down"])                 # a machine that didn't answer...
        w = FakeWorld()
        self.go(w, task="next", now=1010.0)
        self.assertEqual(sorted(w.asked[0]), ["elmbox", "oakbox"])   # ...isn't waited for by the next start
        self.stays("no T3 link", FakeWorld(links={}), task="x", now=2000.0)
        self.stays("signed in", FakeWorld(), now=2000.0, target={"providerInstanceId": "codex"})
        self.stays("didn't say", FakeWorld(info={}), now=2000.0)
        self.assertEqual(self.go(FakeWorld(data={"birchbox": box(8), "oakbox": box(24, disk_free=9.0),
                                                 "elmbox": box(16, disk_free=40.0)}), task="z", now=2000.0)[0]["to"], "elmbox")
        self.state.clear()
        struggling = box(24, psi_mem=40)
        self.assertEqual(self.go(FakeWorld(data={"birchbox": box(8), "oakbox": struggling, "elmbox": box(16)}),
                                 task="y", now=2000.0)[0]["to"], "elmbox")

    def test_a_struggling_machine_sends_work_even_to_a_slightly_better_one(self):
        w = FakeWorld(data={"birchbox": box(8), "oakbox": box(8), "elmbox": None})
        self.stays("has room", w)
        self.assertEqual(self.go(FakeWorld(data=w.data, hot=True), task="z", now=2000.0)[0]["to"], "oakbox")

    def test_a_missing_project_is_copied_in_the_background_and_never_awaited(self):
        w = FakeWorld()
        w.info["oakbox"]["projects"] = {}
        e, out = self.go(w)
        self.assertEqual((e["to"], out["updatedInput"]["target"]["projectId"]), ("elmbox", "p-elm"))  # second best has it
        self.assertEqual(w.jobs, [(("_route-prepare", "oakbox"), json.dumps({"url": URL}))])
        self.go(w, task="again")
        self.assertEqual(len(w.jobs), 1)                             # tried once an hour, not at every start
        w = FakeWorld(links={"oakbox": "e-oak"})
        w.info["oakbox"]["projects"] = {}
        self.stays("don't have its project", w, task="third")
        w = FakeWorld()
        for n in w.info:
            w.info[n]["projects"] = {}
        self.state.clear()
        self.stays("getting a copy", w, task="fourth")               # the next best gets one as well
        self.assertEqual([a[1] for a, _ in w.jobs], ["oakbox", "elmbox"])

    def test_a_machine_that_couldnt_take_the_project_leaves_the_turn_to_the_next(self):
        """Its folder of that name held something else: every start then stayed on a full machine, hour after hour."""
        w = FakeWorld()
        for n in w.info:
            w.info[n]["projects"] = {}
        self.stays("oakbox has more room and is getting a copy", w)
        self.state["cant"] = {"oakbox:github.com/ada/shop": 1000.0}
        self.stays("elmbox has more room and is getting a copy", w, task="b")
        self.assertEqual([a[1] for a, _ in w.jobs], ["oakbox", "elmbox"])
        w.info["elmbox"]["projects"] = {"github.com/ada/shop": "p-elm"}
        self.assertEqual(self.go(w, task="c")[0]["to"], "elmbox")
        self.state["cant"]["elmbox:github.com/ada/shop"] = 1000.0
        w.info["elmbox"]["projects"] = {}
        self.state["cant_why"] = {"oakbox:github.com/ada/shop": "~/shop there is a different repo; left alone."}
        self.stays("couldn't get a copy of its project (oakbox: ~/shop there is a different repo", w, task="d")
        self.assertEqual(self.go(FakeWorld(), task="e")[0]["to"], "oakbox")       # it has it by now

    def test_work_that_needs_a_service_here_stays_also_in_a_worktree(self):
        """Its setup copies the .env file, its tests use the database: elsewhere it has neither."""
        w = FakeWorld(env_needs="its .env.local points at a service on this machine")
        for kw in ({}, {"role": "implementation"}, {"role": "test"}, {"tool": "t3_thread_launch",
                                                                       "workspaceStrategy": {"type": "worktree"}}):
            self.stays(".env.local", w, **kw)
        for role in ("review", "research"):
            self.assertEqual(self.go(w, role=role, task=role)[0]["to"], "oakbox")

    def test_a_copy_cloned_from_the_folder_here_is_the_same_project(self):
        for url, same in (("ada@100.64.0.1:/home/ada/shop", True), ("ssh://ada@birchbox/home/ada/shop/", True),
                          ("birchbox.example.net:/home/ada/shop", True), ("ada@100.64.0.3:/home/ada/shop", False),
                          ("ada@100.64.0.1:/home/ada/other", False), ("/home/ada/shop", False)):
            w = FakeWorld(links={"oakbox": "e-oak"})
            w.info["oakbox"].update(projects={}, clones={url: "p-clone"})
            self.state = {}
            e, out = self.go(w, task=f"case {same}")
            self.assertEqual(e["to"], "oakbox" if same else "birchbox", url)
            if same:      # its origin is this machine: the commit comes from here, never from "origin"
                self.assertEqual(out["updatedInput"]["target"]["projectId"], "p-clone")
                self.assertIn(f"ada@birchbox:{TREE} {SHA}", out["updatedInput"]["task"])
        w.info["oakbox"]["clones"] = {"ada@100.64.0.1:/home/ada/shop": "p-clone"}
        self.stays("don't have its project", w, tool="t3_thread_launch", workspaceStrategy={
            "type": "worktree", "baseRef": "origin/main", "startFromOrigin": True})     # "origin" means something else there

    def test_installed_dependencies_are_only_left_when_this_machine_is_filling_up(self):
        w = FakeWorld(is_warm=True)
        self.stays("dependencies", w, isolation="shared", role="review")
        self.assertEqual(self.go(w, task="own checkout")[0]["to"], "oakbox")        # installs anew either way
        w.data["birchbox"] = box(8, load1=5, load5=5)
        self.assertEqual(self.go(w, isolation="shared", role="review", task="b")[0]["to"], "oakbox")

    # ---- the rewritten call

    def test_delegate(self):
        _, out = self.go(self.verified(), title="Cart", target={"model": "big-model"}, task=f"See {TREE}/src/cart.py and {ROOT}/README.md.")
        got = out["updatedInput"]
        self.assertEqual(got["target"], {"model": "big-model", "environmentId": "e-oak", "projectId": "p-oak"})
        self.assertEqual((got["isolation"], got["title"]), ("worktree", "Cart"))
        self.assertTrue(got["task"].startswith("See ./src/cart.py and ./README.md."), got["task"])
        self.assertIn(f"git switch -q --detach {SHA}", got["task"])      # T3 starts it from the origin's branch
        self.assertIn("git fetch oakbox:<folder> <branch>", got["task"])
        self.assertIn("oakbox", out["additionalContext"])
        self.assertNotIn("permissionDecision", out)                    # never answers a permission question
        ev = {"session_id": "c", "turn_id": "1", "tool_name": "mcp__t3_code__delegate_task",
              "tool_input": {"task": "x", "isolation": "worktree"}}
        for mode, runtime, moved in (("bypassPermissions", "", True), ("default", "auto", False),   # Codex: only where
                                     ("default", "full-access", True)):                             # nobody is asked
            w = FakeWorld()
            w.th["runtime"] = runtime
            _, out = p.place({**ev, "permission_mode": mode}, w, lambda fn: fn({}), 1.0)
            self.assertEqual(bool(out) and out["permissionDecision"] == "allow", moved, (mode, runtime))

    def test_shared_delegates_move_only_when_their_answer_is_the_result(self):
        for role in p.READ_ROLES:
            _, out = self.go(isolation="shared", role=role, task=role)
            self.assertEqual(out["updatedInput"]["isolation"], "worktree")
        for role in (None, "implementation", "design", "general"):
            self.stays("edits files", isolation="shared", role=role)
        self.stays("uncommitted", FakeWorld(ties="the checkout has uncommitted changes"), isolation="shared", role="review")
        self.assertEqual(self.go(FakeWorld(ties="dirty"), task="wt")[0]["to"], "oakbox")   # a worktree never had them

    def test_launch(self):
        ws = {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True, "branch": "cart"}
        got = self.go(tool="t3_thread_launch", workspaceStrategy=ws)[1]["updatedInput"]
        self.assertEqual(got["workspaceStrategy"], ws)
        self.assertEqual((got["environmentId"], got["projectId"], got["runtimeMode"]), ("e-oak", "p-oak", "full-access"))
        self.assertEqual(got["modelSelection"], {"instanceId": "claudeAgent", "model": "big-model",
                                                 "options": {"effort": "high"}})          # as it would inherit
        self.assertEqual(got["message"], "Fix the cart")                                 # exact base: nothing to add
        # no strategy: the project's checkout here becomes a worktree at the same commit there
        got = self.go(self.verified(), tool="t3_thread_launch", message="b", modelSelection={"instanceId": "claudeAgent", "model": "m"})[1]
        self.assertEqual(got["updatedInput"]["workspaceStrategy"],
                         {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True})
        self.assertEqual(got["updatedInput"]["modelSelection"]["model"], "m")
        # a pushed commit that isn't its branch's newest: named in the task
        old = FakeWorld(facts={"url": URL, "sha": SHA, "branch": "main", "tip": False})
        got = self.go(old, tool="t3_thread_launch", message="c", workspaceStrategy={"type": "worktree", "baseRef": "v1"})[1]
        self.assertIn(SHA, got["updatedInput"]["message"])
        self.stays("no task to say so", old, tool="t3_thread_launch", message="",
                   workspaceStrategy={"type": "worktree", "baseRef": "v1"})

    def test_launch_base_left_to_t3_or_taken_from_the_origin(self):
        seen = []
        w = FakeWorld(facts=lambda ref: seen.append(ref) or {"url": URL, "sha": SHA, "branch": "dev", "tip": False})
        got = self.go(w, tool="t3_thread_launch", workspaceStrategy={"type": "worktree"})[1]["updatedInput"]
        self.assertEqual(got["workspaceStrategy"], {"type": "worktree", "startFromOrigin": True})
        got = self.go(w, tool="t3_thread_launch", message="b", workspaceStrategy={
            "type": "worktree", "baseRef": "main", "startFromOrigin": True})[1]["updatedInput"]
        self.assertEqual(got["workspaceStrategy"]["baseRef"], "origin/main")
        self.assertEqual(seen, ["refs/remotes/origin/HEAD", "refs/remotes/origin/main"])

    def test_scratch(self):
        got = self.go(tool="t3_thread_launch", scratch=True)[1]["updatedInput"]
        self.assertTrue(got["scratch"] and got["environmentId"] == "e-oak")
        self.assertFalse({"projectId", "workspaceStrategy"} & set(got))                  # T3 refuses them together
        w = FakeWorld()
        w.th.update(root="/home/ada/.t3/scratch", worktree="/home/ada/.t3/scratch/x")
        got = self.go(w, isolation="shared", role="research", task="Compare two libraries")[1]["updatedInput"]
        self.assertEqual((got["target"]["projectId"], "isolation" in got), ("s-oak", False))
        w.empty = lambda path: False
        self.stays("files the other machine doesn't", w, isolation="shared", role="research", task="b")

    def test_create_threads_is_refused_once_with_the_calls_to_make(self):
        ts = [{"title": "A", "prompt": "do a"}, {"prompt": "do b"}]
        e, out = self.go(tool="create_threads", threads=ts)
        self.assertEqual((out["permissionDecision"], e["to"]), ("deny", ""))
        calls = [json.loads(ln) for ln in out["permissionDecisionReason"].splitlines() if ln.startswith("{")]
        self.assertEqual([(c["title"], c["environmentId"], c["projectId"]) for c in calls],
                         [("A", "e-oak", "p-oak"), ("Thread 2", "e-oak", "p-oak")])
        self.stays("asked again", tool="create_threads", threads=ts)
        self.assertEqual(self.log[-1]["n"], 2)                       # both count as starts here

    # ---- what stays

    def test_the_callers_choice_is_never_changed(self):
        e, out = self.go(target={"environmentId": "e-elm"})
        self.assertEqual((e["to"], out), ("elmbox", None))             # and counts as a start there
        e, out = self.go(tool="t3_thread_launch", environmentId="e-laptop")
        self.assertEqual((e["to"], out), ("", None))
        for ws in ({"type": "existing_worktree", "worktreePath": TREE}, {"type": "root"}):
            self.stays("it was given", tool="t3_thread_launch", workspaceStrategy=ws)
        self.stays("attachments", tool="t3_thread_launch", attachments=[{"id": "1"}])

    # ---- asked once whether it really has to stay

    def full(self, **kw):
        w = FakeWorld(hot=True, **kw)
        w.data["birchbox"].update(load1=20.0, load5=20.0)
        return w

    def test_a_full_machine_asks_once_before_keeping_work_for_its_wording(self):
        for i, (kw, how) in enumerate((
                (dict(task="You work on Shop, on this machine (birchbox), in your own new checkout."), "leave out what says so"),
                (dict(task="First read /etc/../tmp/brief.md"), "birchbox:/path"),
                (dict(isolation="shared", role="implementation"), 'isolation "worktree"'),
                (dict(target={"environmentId": "e-birch-site"}), "leave out the environment id, or use e-oak (oakbox)"))):
            with mock.patch.object(p.os.path, "lexists", return_value=True), \
                 mock.patch.object(p.text_ties, "__defaults__", ((), lambda path: True)):
                e, out = self.go(self.full(), session=f"s{i}", **kw)
                self.assertEqual((e["to"], e["wanted"], out["permissionDecision"]), ("", "oakbox", "deny"), kw)
                self.assertIn(how, out["permissionDecisionReason"])
                again, out = self.go(self.full(), session=f"s{i}", **kw)        # it insists: runs here, no second question
                self.assertEqual((again["to"], out, again["wanted"]), ("birchbox", None, "oakbox"))
                later, out = self.go(self.full(), session=f"s{i}", now=1000.0 + p.ASK_EVERY, **kw)
                self.assertTrue(later["asked"])

    def test_reworded_it_moves(self):
        w = self.full()
        self.assertTrue(self.go(w, task="Work on this machine: fix the cart")[0]["asked"])
        e, out = self.go(w, task="Fix the cart as birchbox:/data/shop/brief.md says")
        self.assertEqual(e["to"], "oakbox")
        self.assertIn("as birchbox:/data/shop/brief.md says", out["updatedInput"]["task"])
        self.assertIn("copy it first (rsync -a)", out["updatedInput"]["task"])

    def test_each_start_of_a_batch_is_asked_about_until_the_session_insists(self):
        jobs = [dict(title=f"Job {i}", task=f"Build part {i}, results on birchbox") for i in range(4)]
        for kw in jobs:
            self.assertTrue(self.go(self.full(), **kw)[0].get("asked"), kw)
        # reworded but still tied: the same start, no second question, and the others are still asked about
        self.stays("names birchbox", self.full(), title="Job 0", task="Build part 0 and leave it on birchbox")
        self.assertTrue(self.go(self.full(), title="Job 4", task="Build part 4, results on birchbox")[0].get("asked"))
        self.stays("names birchbox", self.full(), **jobs[1])
        self.stays("names birchbox", self.full(), title="Job 5", task="Build part 5, results on birchbox")

    def test_a_task_that_says_how_to_read_its_files_from_elsewhere_moves(self):
        for text in ("Read first, on birchbox (elsewhere `ssh birchbox cat ...`), under /data/shop/briefs/: common.md, art.md.",
                     "Read first: birchbox:/data/shop/brief.md. From another machine read it with `ssh birchbox cat ...`."):
            with mock.patch.object(p.text_ties, "__defaults__", ((), lambda path: True)):
                e, out = self.go(self.full(), task=text)
            self.assertEqual(e["to"], "oakbox", text)
            self.assertIn(text, out["updatedInput"]["task"])
            self.assertIn("Copy results back only to a destination the task names", out["updatedInput"]["task"])
        _, out = self.go(self.full(), tool="t3_thread_launch", message=text)
        self.assertIn("Copy results back only", out["updatedInput"]["message"])
        read = "Read first, on birchbox (elsewhere `ssh birchbox cat ...`), under /data/shop/. "
        for text, why in ((read + "Leave a copy in ~/keep on birchbox.", "names birchbox"),
                          (read + "Results: /data/out/glb", "/data/out/glb"), (read + "Keep it on this machine.", "this machine"),
                          ("Never run it from another machine, `ssh birchbox cat x` fails", "this machine"),
                          ("From another machine: `ssh birchbox cat x > y`", "names birchbox"),
                          ("From another machine: `ssh birchbox cat x && echo done`", "names birchbox"),
                          ("From another machine: `ssh birchbox rg --pre cmd x`", "names birchbox"),
                          ("Read on birchbox (elsewhere `ssh oakbox cat x`)", "names birchbox"),
                          (read + "Use http://localhost:4000/", "localhost:4000"),
                          ("From another machine: `ssh birchbox systemctl restart shop`", "names birchbox")):
            self.assertIn(why, p.text_ties(text, ["birchbox", "oakbox"], "/home/ada", exists=lambda path: True), text)
        self.assertIn("names birchbox", p.text_ties("Elsewhere `ssh birchbox cat ~/shop/a`", ["birchbox"], "/home/ada", [ROOT]))

    def test_ssh_read_cannot_override_an_explicit_destination(self):
        read = "(elsewhere `ssh birchbox cat /data/brief`)"
        for action in ("Save the output", "Run the build", "Leave results"):
            self.stays("names birchbox", task=f"{action} on birchbox {read}, under /data/out")
        for rule in ("Do not run elsewhere.", "Don't run it elsewhere.", "Never start this elsewhere.",
                     "Never run the build elsewhere.", "Run only here.", "Only run the tests here.",
                     "Don't send these results anywhere else.", "Keep this job here."):
            self.state.clear()
            self.stays("this machine", task=f"Read first, on birchbox {read}. {rule}")

    def test_nobody_is_asked_without_a_reason_to(self):
        self.stays("this machine", task="Run it on this machine")                 # it has room itself
        w = self.full(links={})
        self.stays("this machine", w, task="Run it on this machine")              # nowhere linked to go
        w = self.full()
        for n in w.links:
            w.data[n].update(load1=30.0, load5=30.0)
        self.stays("this machine", w, task="Run it on this machine")              # the others are full too
        self.stays("localhost:3000", self.full(), task="Test http://localhost:3000/cart")     # a real tie
        self.assertEqual(self.go(self.full(), target={"environmentId": "e-elm"})[0]["to"], "elmbox")

    def test_the_week_in_numbers(self):
        w = self.full()
        self.go(w, task="Work on this machine")
        self.go(w, task="Work on this machine")
        self.go(w, task="Fix the cart")
        self.go(w, target={"environmentId": "e-elm"})
        got = p.week(self.log, 1001.0)
        self.assertEqual({k: got[k] for k in ("starts", "moved", "chosen", "kept", "asked")},
                         {"starts": 3, "moved": 1, "chosen": 1, "kept": 1, "asked": 1})
        self.assertEqual(got["why"], ["the task is about this machine"])

    def test_a_subscription_never_becomes_a_paid_key_but_the_same_endpoint_may_move(self):
        w = FakeWorld(bills={"claudeAgent": "subscription"})
        for n in w.info:
            w.info[n]["billing"] = {"claudeAgent": "api_key"}
        self.stays("isn't signed in on a machine with more room", w)
        w.bills = {"claudeAgent": "api_key"}                       # paid here as well: the caller's own choice
        self.assertEqual(self.go(w, task="b")[0]["to"], "oakbox")

    def test_a_machine_that_isnt_in_the_list_never_gets_work(self):
        w = FakeWorld(links={"laptop": "e-laptop", "oakbox": "e-oak"})
        self.assertNotIn("e-laptop", {self.go(w, task=str(i))[0]["to"] for i in range(20)})

    def test_live_thread_messages_need_a_confirmed_return_path(self):
        task = {"role": "review", "task": "Send progress to the parent thread with t3_thread_send"}
        w = FakeWorld()
        w.th["id"] = "parent-private"
        self.stays("cannot send updates", w, **task)
        w.info["elmbox"].update(tell=True, env="e-elm")
        with tempfile.TemporaryDirectory() as tmp, mock.patch("sbtell.database", return_value=Path(tmp) / "returns.sqlite"):
            entry, out = self.go(w, **task)
        self.assertEqual(entry["to"], "elmbox")
        note = out["updatedInput"]["task"]
        self.assertIn("box t3 tell", note)
        self.assertNotIn("parent-private", note)
        address = re.search(r"birchbox\.[a-f0-9]{48}", note)[0]
        self.assertNotIn(address, json.dumps(entry) + out["additionalContext"])
        task["target"] = {"environmentId": "chosen"}
        self.assertEqual(p.stay_reason("delegate_task", task), "explicit")

    def tell_worker(self):
        w = FakeWorld()
        w.th["id"] = "parent-private"
        w.info["oakbox"].update(tell=True, env="e-oak")
        return w

    def test_only_a_clear_parent_destination_can_move(self):
        w = self.tell_worker()
        with mock.patch("sbtell.note", return_value=" return address") as note:
            for task in ("Send it with t3_thread_send to thread 1111 (the release thread), not to me",
                         "Report to the parent via t3_thread_send, threadId=other",
                         "Send progress with t3_thread_send",
                         "Use t3_thread_send to the release thread",
                         "Use t3_thread_send to message a reviewer, not the parent",
                         "Use t3_thread_send to the parent thread 1111",
                         "Use t3_thread_send to me and to thread 123",
                         "Use t3_thread_send to me and the reviewer",
                         "Use t3_thread_send to message the release team. My thread is thread parent-private.",
                         "Use t3_thread_send to me. See thread 1111 for details.",
                         "Use t3_thread_send to thread parent-private-other"):
                self.stays("recipient", w, task=task)
            note.assert_not_called()
            for task in ("Send me progress via t3_thread_send", "Use t3_thread_send to thread parent-private",
                         'Use t3_thread_send with {"threadId":"parent-private"}'):
                entry, out = self.go(w, task=task)
                self.assertEqual(entry["to"], "oakbox", entry)
                self.assertIn("return address", out["updatedInput"]["task"])

    def test_address_failure_only_keeps_required_updates_local_and_counts_once(self):
        for error in (OSError("full"), sqlite3.OperationalError("locked"), sqlite3.DatabaseError("damaged")):
            self.state.clear()
            w = self.tell_worker()
            with mock.patch("sbtell.note", side_effect=error):
                self.stays("return address", w, task="Send progress to me with t3_thread_send")
                self.assertEqual(p.pending(self.state["sent"], 1000), {"birchbox": 1})
                for field in ("attempts", "seen", "moved"):
                    self.assertFalse(self.state.get(field))
                entry, out = self.go(w)
                self.assertEqual(entry["to"], "oakbox")
                self.assertNotIn("box t3 tell", out["updatedInput"]["task"])
                self.assertEqual(p.pending(self.state["sent"], 1000), {"birchbox": 1, "oakbox": 1})

    def test_explicit_worker_keeps_target_and_gets_return_address_when_possible(self):
        w = self.tell_worker()
        target = {"environmentId": "e-oak", "projectId": "chosen", "model": "m"}
        with mock.patch("sbtell.note", return_value=" return address") as note:
            entry, out = self.go(w, target=target, isolation="shared")
            self.assertEqual(entry["to"], "oakbox")
            self.assertEqual(out["updatedInput"], {"task": "Fix the cart return address", "isolation": "shared", "target": target})
            self.assertNotIn("return address", str(entry))
            self.call = {"turn_id": "turn"}
            w.th["runtime"] = "approval-required"
            self.assertIsNone(self.go(w, target=target, mode="default")[1])
            w.info["oakbox"]["env"] = "changed"
            self.assertIsNone(self.go(w, target=target)[1])
            note.assert_called_once()
            w.info["oakbox"]["env"] = "e-oak"
            note.side_effect = OSError("full")
            entry, out = self.go(w, target=target)
            self.assertEqual((entry["to"], out), ("oakbox", None))

    def test_text_that_needs_this_machine(self):
        have = {"/home/ada/data/big.csv", "/home/ada/my notes.txt", "/tmp/shot.png", "/etc/hosts"}
        for text, why in (("Restart the service on oakbox", "names oakbox"), ("What's on this machine?", "this machine"),
                          ("Test http://localhost:3000/cart", "localhost:3000"), ("Load ~/data/big.csv.", "~/data/big.csv"),
                          ("Look at /tmp/shot.png", "/tmp/shot.png"), ("Load $HOME/data/big.csv", "~/data/big.csv"),
                          ("Load ${HOME}/data/big.csv", "big.csv"), ("open file:///home/ada/data/big.csv", "big.csv"),
                          ("csv:/home/ada/data/big.csv", "big.csv"), ("cat '/home/ada/my notes.txt'", "my notes.txt"),
                          ("DB_URL=postgres://u:p@localhost/shop", "localhost"),
                          ("curl http://localhost/cart", "localhost"), ("Port 3000 on localhost.", "on localhost"),
                          ("Redis is at [::1]", "at [::1]"), ("Keep it on the same machine", "this machine"),
                          ("Don't move this to another machine", "this machine"), ("Run it here.", "this machine")):
            self.assertIn(why, p.text_ties(text, ["birchbox", "oakbox"], "/home/ada", exists=have.__contains__), text)
        for text in ("Add a route /api/cart and see /etc/hosts", "Never use localhost in links", "Fix https://x.dev/home/ada",
                     "the oakboxes page", f"Fix {TREE}/a.py", "and/or", "Read ~/other/none.txt",
                     "See oakbox:/srv/x/a.csv and ada@oakbox:~/b", "See http://localhost.example.net/x", "Start here: README.md", f"Fix $HOME/{TREE[10:]}/a.py"):
            self.assertEqual(p.text_ties(text, ["birchbox", "oakbox"], "/home/ada", [TREE], have.__contains__), "", text)
        self.stays("names elmbox", task="Deploy to elmbox")
        self.stays("isn't committed", task=f"Follow {TREE}/notes.md")
        self.stays("isn't committed", task="Follow ~/shop/notes.md")

    def test_local_url_secrets_are_absent_from_placement_reasons_and_logs(self):
        for address in ("localhost", "127.0.0.1:4000", "[::1]:5432"):
            task = f"Test postgres://sample-user:sample-pass@{address}/sample-db?key=sample-key#sample-link"
            self.stays(address, self.full(), title=task, task=task)
            self.assertNotIn("sample-", json.dumps(self.log))
        with tempfile.TemporaryDirectory(dir=sbtestenv.TMP) as home:
            row = {"ts": 1, "title": task, "why": f"the task uses {task}"}
            p.write_log(home, row)
            with open(os.path.join(home, p.LOG_REL), "r+") as f:
                self.assertNotIn("sample-", f.read())
                f.write(json.dumps(row) + "\n")  # an older, unredacted entry
            rows = p.read_log(home)
            self.assertEqual(len(rows), 2)
            self.assertNotIn("sample-", json.dumps(rows))

    def test_localize(self):
        self.assertEqual(p.localize(f"cd {TREE} && cat ~/shop/a/b.py; ls {ROOT}. {ROOT}-old/x", [TREE, ROOT], "/home/ada"),
                         f"cd your checkout && cat ./a/b.py; ls your checkout. {ROOT}-old/x")
        self.assertEqual(p.localize(f"$HOME/shop/a ${{HOME}}/shop/b file://{ROOT}/c", [ROOT], "/home/ada"), "./a ./b ./c")

    def test_commits_only_here_are_fetched_from_this_checkout_when_the_other_machine_can(self):
        only_here = {"url": URL, "sha": SHA, "branch": "", "tip": False}
        w = FakeWorld(facts=only_here)
        w.info["oakbox"]["back"] = ""                                  # it can't reach this machine: the next best can
        e, out = self.go(w)
        self.assertEqual(e["to"], "elmbox")
        self.assertIn(f"git fetch -q ada@birchbox:{TREE} {SHA} && git switch -q --detach {SHA}", out["updatedInput"]["task"])
        self.assertEqual(w.offered, [(TREE, SHA, [])])
        self.state["offered"] = {"/tmp\nold": 1000.0 - 90000}
        self.go(w, task="a day later")
        self.assertEqual(w.offered[-1], (TREE, SHA, [["/tmp", "old"]]))
        self.assertEqual(list(self.state["offered"]), [f"{TREE}\n{SHA}"])
        got = self.go(FakeWorld(facts=only_here), tool="t3_thread_launch", workspaceStrategy={
            "type": "worktree", "baseRef": "cart"})[1]["updatedInput"]
        self.assertIn(f"ada@birchbox:{ROOT} {SHA}", got["message"])
        self.assertNotIn("baseRef", got["workspaceStrategy"])           # a local name means nothing over there
        w.info["elmbox"]["back"] = ""
        self.stays("only on this machine", w, task="b")
        self.stays("no origin", FakeWorld(facts=None), task="c")

    def test_same_request_id_does_not_start_a_second_copy_here(self):
        self.go(clientRequestId="attempt1")
        entry, out = self.go(clientRequestId="attempt1")
        self.assertTrue(entry["duplicate"])
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertEqual(p.week(self.log, 1010)["starts"], 1)
        self.assertEqual(len(self.state["sent"]), 1)

    def test_concurrent_hub_requests_reserve_a_remote_start_once(self):
        w = self.verified()
        info = w.infos
        def ask(names):
            self.go(self.verified(), clientRequestId="same", now=1000.01)
            return info(names)
        w.infos = ask
        entry, out = self.go(w, clientRequestId="same")
        self.assertTrue(entry["duplicate"])
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertEqual(len(self.state["sent"]), 1)

    def test_model_rejection_skips_only_that_model_on_that_worker(self):
        with tempfile.NamedTemporaryFile("w+") as log:
            self.call = {"transcript_path": log.name, "tool_use_id": "a"}
            self.assertEqual(self.go(self.verified())[0]["to"], "oakbox")
            log.write(json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                                                           "is_error": True, "content": "model_unavailable private details"}]}}))
            log.flush()
            self.call["tool_use_id"] = "b"
            self.assertEqual(self.go(self.verified())[0]["to"], "elmbox")
            self.assertNotIn("bad", self.state)
            self.assertNotIn("private details", json.dumps(self.state))
            self.assertEqual(self.go(self.verified(), target={"model": "m"})[0]["to"], "oakbox")
            self.assertEqual(self.go(self.verified(), task="later", now=2000)[0]["to"], "oakbox")

    def test_a_failed_start_runs_here_when_asked_again(self):
        self.assertEqual(self.go(clientRequestId="1")[0]["to"], "oakbox")
        w = FakeWorld()
        e, _ = self.go(w, clientRequestId="2")
        self.assertEqual((e["to"], e["why"]), ("birchbox", "asked again after oakbox was tried"))
        self.assertEqual(w.jobs, [(("_route-refresh",), None)])         # was it the link? T3 knows now
        self.assertEqual(self.go(task="other")[0]["to"], "elmbox")      # nothing more goes to oakbox for a while
        self.assertEqual(self.go(session="s2", now=1000.0 + p.RETRY_WINDOW)[0]["to"], "oakbox")

    def test_the_same_call_again_is_only_a_retry_when_the_first_one_failed(self):
        """Three reviewers with one and the same task aren't two failures."""
        log = tempfile.NamedTemporaryFile("w+", suffix=".jsonl")
        self.addCleanup(log.close)

        def say(kind, call, **kw):
            key = "id" if kind == "tool_use" else "tool_use_id"
            log.write(json.dumps({"message": {"content": [{"type": kind, key: call, **kw}]}}) + "\n")
            log.flush()

        def go(call, **kw):
            say("tool_use", call)
            self.call = {"transcript_path": log.name, "tool_use_id": call}
            return self.go(**kw)[0]
        self.call = {"transcript_path": log.name, "tool_use_id": "t1"}
        self.assertEqual(self.go()[0]["to"], "oakbox")
        self.assertEqual(go("t2")["to"], "oakbox")     # t1 isn't even in the transcript: both are in one message
        say("tool_use", "t1")
        say("tool_result", "t1", content="ok")
        say("tool_result", "t2", is_error=True)
        self.assertNotIn("bad", self.state)
        self.assertIn("asked again after oakbox", go("t3")["why"])    # this one is for t2
        self.assertIn("oakbox", self.state["bad"])
        self.assertEqual(go("t4")["to"], "elmbox")                    # and that was all
        self.assertEqual(p.call_result("/nonexistent", "t1"), "")

    def test_state_of_an_older_version(self):
        key = p.fingerprint("s1", "delegate_task", {"task": "Fix the cart", "isolation": "worktree"})
        self.state = {"seen": {key: 990.0}, "moved": {key: "oakbox"}}
        self.stays("asked again after oakbox")

    def test_not_ours(self):
        self.assertEqual(p.place({"tool_name": "mcp__crew__delegate_task", "tool_input": {"task": "x"}}, FakeWorld(),
                                 lambda fn: fn({}), 1.0), (None, None))
        self.assertEqual(self.go(tool="t3_thread_list"), (None, None))
        self.stays("isn't one of T3's", FakeWorld(th=None))


class Hook(unittest.TestCase):
    """The process around place(): always an answer in time, never a blocked start."""

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        # A delayed alarm can ask for a refresh even after the watchdog
        # answered. Keep all background work inside this fixture.
        self.background = self.enterContext(mock.patch.object(p.World, "background"))
        self.sb = mock.Mock(boxes=lambda cfg: {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"})

    def run_hook(self, stdin='{"tool_name": "mcp__t3__delegate_task", "tool_input": {}}', cfg=None, place=None):
        out = io.StringIO()
        with mock.patch.object(p, "place", place or (lambda *a: ({"ts": 1, "to": "oakbox"}, {"updatedInput": {"a": 1}}))), \
                mock.patch("sys.stdout", out):
            p.run_hook(self.sb, cfg or {}, "ada", self.home, io.StringIO(stdin))
        return out.getvalue()

    def test_answer_and_log(self):
        self.assertEqual(json.loads(self.run_hook()), {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                                              "updatedInput": {"a": 1}}})
        self.assertEqual(p.read_log(self.home)[0]["to"], "oakbox")

    def test_errors_and_junk_let_the_call_run(self):
        def boom(*a):
            raise RuntimeError("x")
        self.assertEqual(self.run_hook(place=boom), "")
        self.assertIn("RuntimeError", p.read_log(self.home)[-1]["why"])
        for junk in ("[]", "nope"):
            self.assertEqual(self.run_hook(stdin=junk), "")

    def test_the_deadline_ends_a_hang(self):
        with mock.patch.object(p, "DEADLINE", 0.1):
            t = time.monotonic()
            def stuck(*a):
                try:
                    time.sleep(5)
                except Exception:  # noqa: BLE001 - code on the way that swallows errors must not swallow the deadline
                    time.sleep(5)
            self.assertEqual(self.run_hook(place=stuck), "")
        self.assertLess(time.monotonic() - t, 2)
        self.assertIn("too long", p.read_log(self.home)[-1]["why"])
        self.background.assert_called_once_with("_route-refresh")       # so that the next start doesn't wait for the same thing

    def test_links_from_hours_ago_do_and_are_read_again_later(self):
        """Reading them takes seconds: a start that waited for it ran out of time, every time."""
        w = p.World(self.sb, {}, "ada", self.home)
        self.sb.read_json = read_json
        path = os.path.join(self.home, p.sbbalance.ENVS_REL)
        os.makedirs(os.path.dirname(path))
        env = {"label": "oakbox", "environmentId": "e1", "status": "reachable", "expiresAt": "2099-01-01T00:00:00Z"}
        with mock.patch.object(p.sbbalance, "t3_envs", side_effect=AssertionError("waited")):
            self.assertEqual(w.envs(wait=False), {})
            for age, e, want, calls in ((7200, env, {"oakbox": "e1"}, 1), (30, env, {"oakbox": "e1"}, 0),
                                        (90, {**env, "status": "unreachable"}, {}, 1),
                                        (30, {**env, "lastError": "The link to oakbox lost its credential. Link it again."}, {}, 0),
                                        (30, {**env, "expiresAt": "2020-01-01T00:00:00Z"}, {}, 0)):
                self.background.reset_mock()
                with open(path, "w") as f:
                    json.dump({"ts": time.time() - age, "envs": [e]}, f)
                self.assertEqual((w.envs(), self.background.call_count), (want, calls), (age, e))

    NEEDS = json.dumps({"tool_name": "mcp__t3__delegate_task", "tool_use_id": "c2", "session_id": "s", "tool_input": {
        "task": "Fix it\n```treehouse-needs\ntools: node\n```"}})

    def test_tracked_work_is_refused_when_nobody_made_sure(self):
        """An error or no time: another call may have started the very same meanwhile. The rest runs as it was."""
        named = json.loads(self.NEEDS)
        named["tool_input"] = {"task": "Fix it", "clientRequestId": "r1"}
        plain = {**named, "tool_input": {"task": "Fix it"}}

        def boom(*a):
            raise RuntimeError("x")
        with mock.patch.object(p, "DEADLINE", 0.1):
            for place in (boom, lambda *a: time.sleep(5)):
                self.assertEqual(self.run_hook(stdin=json.dumps(named), place=place), "")      # an id alone: T3 here knows it
                for ev in (self.NEEDS, ):
                    out = json.loads(self.run_hook(stdin=ev, place=place))["hookSpecificOutput"]
                    self.assertEqual(out["permissionDecision"], "deny")
                    self.assertIn("without clientRequestId and without a treehouse-needs block", out["permissionDecisionReason"])
                    self.assertTrue(p.read_log(self.home)[-1]["duplicate"])
                self.assertEqual(self.run_hook(stdin=json.dumps(plain), place=place), "")

    def test_an_id_that_went_elsewhere_isnt_started_here_when_the_hook_fails(self):
        """The ledger, the state file and the log each know it alone."""
        ev = {**json.loads(self.NEEDS), "tool_input": {"task": "Fix it", "clientRequestId": "r1"}}
        work = p.tracked(ev, False)
        row = {"task": "t", "request": work["request"], "attempt": 1, "to": "oakbox", "id": "th-1", "ts": time.time(), "state": "open", "call": "", "sub": "",
               "model": "", "marked": True, "block": False}

        def ledger(home):
            p.sbstarts.Ledger(home).change(time.time(), lambda rows: rows.append(row))

        def state(home):
            p.with_state(home)(lambda s: p.stamp(s, "away", work["request"], time.time()))

        def log(home):
            os.makedirs(os.path.join(home, ".sharedbox"), exist_ok=True)
            p.write_log(home, {"ts": time.time(), "tool": "delegate_task", "from": "birchbox", "to": "oakbox", "request": work["request"]})

        def boom(event, w, store, now):
            w.name = "birchbox"
            raise RuntimeError("x")
        for knows in (ledger, state, log, None):
            home = tempfile.mkdtemp(dir=sbtestenv.TMP)
            if knows:
                knows(home)
            if knows is not ledger:
                os.makedirs(os.path.join(home, ".sharedbox"), exist_ok=True)
                with open(p.sbstarts.Ledger(home).path, "w") as f:
                    f.write("{")
            with mock.patch.object(p, "place", boom):
                out = self.hook_in(home, json.dumps(ev))
            self.assertEqual("deny" in out, bool(knows), knows)

    def test_a_request_routed_before_an_update_isnt_started_here_when_time_is_up(self):
        """Its record is in the state file, which somebody else holds locked."""
        import fcntl
        ev = {**json.loads(self.NEEDS), "tool_input": {"task": "Fix it", "clientRequestId": "r1"}}
        for age, held in ((60, True), (p.RETRY_WINDOW + 60, False)):
            home = tempfile.mkdtemp(dir=sbtestenv.TMP)
            p.with_state(home)(lambda s: s.update(attempts={p.tracked(ev, False)["old"]: time.time() - age}))
            with open(os.path.join(home, p.STATE_REL) + ".lock", "a") as lock, mock.patch.object(p, "DEADLINE", 0.2), \
                    mock.patch.multiple(p.World, here=lambda w: "birchbox", thread=lambda w, s: None, start_note=lambda *a: ""):
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual("deny" in self.hook_in(home, json.dumps(ev)), held)

    def test_an_id_repeated_ten_times_here_is_never_held_whatever_the_ledger(self):
        """As it always was: the call reaches T3 unchanged each time, and T3 answers with the first result."""
        import fcntl
        fake = FakeWorld()
        with mock.patch.multiple(p.World, here=lambda w: "birchbox", thread=lambda w, s: fake.th, start_note=lambda *a: "",
                                 envs=lambda w, wait=True: {}, numbers=lambda w, here, skip: [{"name": "birchbox", "data": box(24)}], speeds=lambda w: {},
                                 struggling=lambda w: False, started=mock.Mock(side_effect=AssertionError("asked a machine"))), \
                mock.patch.object(p, "LEDGER_WAIT", 0.05):
            for state in ("fine", "damaged", "locked"):
                home = tempfile.mkdtemp(dir=sbtestenv.TMP)
                path = p.sbstarts.Ledger(home).path
                os.makedirs(os.path.dirname(path))
                if state == "damaged":
                    with open(path, "w") as f:
                        f.write("{")
                with open(path + ".lock", "w") as lock:
                    if state == "locked":
                        fcntl.flock(lock, fcntl.LOCK_EX)
                    for i in range(10):
                        ev = json.dumps({**json.loads(self.NEEDS), "tool_use_id": f"c{i}", "permission_mode": "bypassPermissions",
                                         "tool_input": {"task": "Restart it on this machine", "clientRequestId": "r1"}})
                        self.assertEqual(self.hook_in(home, ev), "", (state, i))
                self.assertEqual({e["to"] for e in p.read_log(home)}, {"birchbox"})
                if state == "fine":
                    self.assertEqual(len(p.sbstarts.Ledger(home).read(time.time())), 1)
                    self.assertFalse(p.sbstarts.Ledger(home).read(time.time())[0]["marked"])

    def test_a_timeout_never_lets_the_same_work_start_twice(self):
        """Another hook moved this very request while this one was choosing, and then its time was up."""
        fake = FakeWorld()
        with mock.patch.multiple(p.World, here=lambda w: "birchbox", thread=lambda w, s: fake.th, start_note=lambda *a: ""):
            for body in ({"task": "Fix it", "clientRequestId": "r1", "target": {"environmentId": "e-oak"}}, {**json.loads(self.NEEDS)["tool_input"],
                                                                                                           "target": {"environmentId": "e-oak"}}):
                home = tempfile.mkdtemp(dir=sbtestenv.TMP)
                ev = json.dumps({**json.loads(self.NEEDS), "tool_input": body})
                outs, slow = [], [True]

                def envs(w, wait=True, slow=slow, home=home, ev=ev, outs=outs):
                    if slow.pop() if slow else False:
                        outs.append(self.hook_in(home, ev))      # the other one, from start to end
                        time.sleep(5)
                    return {"oakbox": "e-oak"}
                with mock.patch.object(p.World, "envs", envs), mock.patch.object(p, "DEADLINE", 0.5):
                    outs.append(self.hook_in(home, ev))
                said = [json.loads(o)["hookSpecificOutput"].get("permissionDecision", "start") if o else "start" for o in outs]
                self.assertEqual(said, ["start", "deny"])
                self.assertEqual(len(p.sbstarts.Ledger(home).read(time.time())), 1)

    def hook_in(self, home, ev):
        import signal
        out, was = io.StringIO(), signal.getitimer(signal.ITIMER_REAL)[0]
        with mock.patch("sys.stdout", out):
            p.run_hook(self.sb, {}, "ada", home, io.StringIO(ev))
        if was:      # the outer hook's own alarm goes on
            signal.setitimer(signal.ITIMER_REAL, was)
        return out.getvalue()

    def test_a_reservation_whose_yes_never_went_out_is_taken_back(self):
        import fcntl
        w = p.World(self.sb, {}, "ada", self.home)
        w.start, row = "th-1", {"task": "t", "request": "", "attempt": 1, "to": "oakbox", "id": "th-1", "ts": 1.0, "state": "open", "call": "", "sub": "", "model": "",
                                "marked": True, "block": True}
        w.ledger().change(1.0, lambda rows: rows.append(row))
        with open(w.ledger().path + ".lock", "w") as f:        # never waits for long: the hook's time is up already
            fcntl.flock(f, fcntl.LOCK_EX)
            free = threading.Timer(3, fcntl.flock, (f, fcntl.LOCK_UN))
            free.start()
            t = time.monotonic()
            p.release(w, 1.0)
            free.cancel()
        self.assertLess(time.monotonic() - t, 1.5)
        p.release(w, 1.0)
        self.assertEqual(w.ledger().read(1.0), [])

    def test_the_process_ends_also_where_no_signal_gets_through(self):
        """A program in C or a disk that hangs: Python never gets to run the alarm."""
        import signal
        import threading
        left = threading.Event()

        def deaf(*a):
            signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])
            try:
                self.assertTrue(left.wait(5))
                time.sleep(0.05)
            finally:
                signal.signal(signal.SIGALRM, signal.SIG_IGN)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
            return {"ts": 1, "to": "oakbox"}, {"updatedInput": {}}
        out, t = io.StringIO(), time.monotonic()
        with mock.patch.object(p, "DEADLINE", 0.05), mock.patch.object(p, "LEAVE_BY", 0.2), mock.patch.object(p, "place", deaf), \
                mock.patch("sys.stdout", out):
            p.run_hook(self.sb, {}, "ada", self.home, io.StringIO(self.NEEDS), leave=lambda code: left.set())
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(out.getvalue().count("permissionDecision\": \"deny"), 1)         # its own answer comes too late: there is only one
        self.assertNotIn("updatedInput", out.getvalue())

    def test_the_whole_hook_leaves_in_time_with_everything_hanging(self):
        """Its own process, a ledger and a state somebody else holds locked, a T3 that never answers."""
        self.assertLess(p.LEAVE_BY, 8)
        code = ("import sys, io, time, fcntl, os, json; sys.path[:0] = ['tests', 'lib']; import sbtestenv, sbplace as p, types\n"
                "home = sys.argv[1]; p.DEADLINE, p.LEAVE_BY = 0.6, 0.9; os.makedirs(home + '/.sharedbox', exist_ok=True)\n"
                "for f in (p.STATE_REL, p.sbstarts.FILE_REL):\n    fd = os.open(os.path.join(home, f) + '.lock', os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "p.World.background = lambda *a, **k: None\n"
                "p.World.here = lambda w: 'birchbox'; p.World.thread = p.World.envs = p.World.numbers = lambda *a, **k: time.sleep(60)\n"
                "sb = types.SimpleNamespace(boxes=lambda cfg: {'birchbox': '100.64.0.1', 'oakbox': '100.64.0.2'}, read_json=lambda p, d: d)\n"
                "p.run_hook(sb, {}, 'ada', home, io.StringIO(sys.argv[2]))")
        t = time.monotonic()
        r = subprocess.run([sys.executable, "-c", code, self.home, self.NEEDS], capture_output=True, text=True, timeout=30,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual((r.returncode, json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"), r.stderr)
        self.assertLess(time.monotonic() - t, 4)

    def test_the_dry_run_goes_on_after_the_answer(self):
        w = p.World(self.sb, {}, "ada", self.home)
        self.assertFalse(w.dry_run())
        p.set_mark(os.path.join(self.home, p.DRY_REL), True)
        self.assertTrue(w.dry_run())
        self.assertIn("updatedInput", self.run_hook(place=lambda *a: ({"ts": 1, "to": "oakbox", "compare": {"key": "k"}}, {"updatedInput": {}})))
        self.assertEqual(self.background.call_args[0], ("_route-compare",))
        self.assertEqual(json.loads(self.background.call_args[1]["stdin"])["to"], "oakbox")
        self.assertNotIn("compare", p.read_log(self.home)[-1])

    def test_a_slow_lookup_on_the_side_is_left_out(self):
        t = time.monotonic()
        self.assertEqual(p.later(lambda: time.sleep(5) or "late", "")(0.05), "")
        self.assertEqual(p.later(lambda: 1 / 0, "none")(1), "none")
        self.assertLess(time.monotonic() - t, 2)

    def test_off_switches(self):
        self.assertEqual(self.run_hook(cfg={"BALANCE": "0"}), "")
        p.set_on(self.home, False)
        self.assertEqual(self.run_hook(), "")
        p.set_on(self.home, True)
        self.assertNotEqual(self.run_hook(), "")

    def test_the_log_is_trimmed(self):
        for i in range(3000):
            p.write_log(self.home, {"ts": i, "why": "x" * 100})
        self.assertLess(os.path.getsize(os.path.join(self.home, p.LOG_REL)), 260_000)
        self.assertEqual(p.read_log(self.home)[-1]["ts"], 2999)

    def test_report(self):
        r = {"on": True, "machine_on": True, "here": "birchbox", "machines": [
            {"name": "birchbox", "room": 4.5, "cores": 8, "agents": 3, "person": True, "recent_starts": 0},
            {"name": "oakbox", "room": None, "cores": None, "agents": None, "person": None, "recent_starts": 0}],
            "decisions": [{"ts": time.time(), "tool": "delegate_task", "title": "Cart", "from": "birchbox", "to": "oakbox",
                           "why": "room 22 there, 5 here", "ms": 300}]}
        t = p.report_text(r)
        for want in ("someone is using it (here)", "oakbox           doesn't answer", "moved to oakbox", "room 22 there"):
            self.assertIn(want, t)
        self.assertIn("box balance on", p.report_text({**r, "on": False}))


    def test_a_machine_that_says_nothing_about_its_projects_is_waited_for_once(self):
        w = p.World(self.sb, {}, "ada", self.home)
        self.sb.read_json = read_json
        with mock.patch.object(p.World, "refresh", return_value={}) as ask:
            for _ in range(3):
                self.assertEqual(w.infos(["oakbox"]), {})
        ask.assert_called_once_with(["oakbox"], p.INFO_WAIT)
        self.assertEqual(self.background.call_args_list, [mock.call("_route-refresh")] * 3)


class Checkout(unittest.TestCase):
    """The git questions, against real repositories."""

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=sbtestenv.TMP)
        self.origin, self.repo = os.path.join(self.d, "origin.git"), os.path.join(self.d, "repo")
        self.git("init", "-q", "--bare", "-b", "main", self.origin)
        self.git("init", "-q", "-b", "main", self.repo)
        self.git("remote", "add", "origin", self.origin, cwd=self.repo)
        self.commit("one")
        self.git("push", "-q", "origin", "main", cwd=self.repo)
        self.git("remote", "set-url", "origin", URL, cwd=self.repo)

    def git(self, *a, cwd=None):
        return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.net", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        with open(os.path.join(self.repo, "f"), "w") as f:
            f.write(text)
        self.git("add", "f", cwd=self.repo)
        self.git("commit", "-qm", text, cwd=self.repo)

    def test_pushed_or_not(self):
        f = p.git_facts(self.repo)
        self.assertEqual((f["url"], f["branch"], f["tip"], len(f["sha"])), (URL, "main", True, 40))
        self.commit("two")
        self.assertEqual((p.git_facts(self.repo)["branch"], p.git_facts(self.repo)["tip"]), ("", False))   # only here
        self.assertEqual(p.git_facts(self.repo, ref="refs/remotes/origin/main")["sha"], f["sha"])
        self.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.repo)
        self.assertFalse(p.git_facts(self.repo, ref="HEAD~1")["tip"])
        self.git("remote", "set-url", "origin", self.origin, cwd=self.repo)
        self.assertIsNone(p.git_facts(self.repo))                                   # a folder on this machine

    def test_ties(self):
        self.assertEqual(p.checkout_ties(self.repo, listening=lambda r: False), "")
        self.assertIn("server", p.checkout_ties(self.repo, listening=lambda r: True))
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write(".env\n")
        self.assertIn("uncommitted", p.checkout_ties(self.repo, listening=lambda r: False))
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-qm", "i", cwd=self.repo)
        with open(os.path.join(self.repo, ".env"), "w") as f:
            f.write("DATABASE_URL=postgres://localhost/shop\n")
        self.assertIn(".env", p.checkout_ties(self.repo, listening=lambda r: False))

    def test_a_commit_only_here_can_be_fetched_after_its_branch_moved_on(self):
        """The command the task gives, against a server without protocol 2 (ssh servers drop its variable)."""
        sha = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.commit("later")
        self.git("commit", "--amend", "-qm", "and its branch no longer has it", cwd=self.repo)
        w = p.World.__new__(p.World)
        self.assertTrue(w.offer(self.repo, sha))
        self.assertEqual(self.git("branch", "--format=%(refname)", cwd=self.repo), "refs/heads/main")    # nothing people see
        child = os.path.join(self.d, "child")
        self.git("init", "-q", child)
        cmd = re.search(r"`(git fetch.*?)`", p.pin_text(sha, f"{self.repo} {sha}")).group(1)
        old = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.version", "GIT_CONFIG_VALUE_0": "0"}
        subprocess.run(cmd, shell=True, check=True, cwd=child, capture_output=True, env={**os.environ, **old})
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=child), sha)
        w.offer(self.repo, self.git("rev-parse", "HEAD", cwd=self.repo), [(self.repo, sha)])
        self.assertNotIn(sha, self.git("for-each-ref", "refs/treehouse", cwd=self.repo))

    def test_files_that_only_this_checkout_has(self):
        w, sha = p.World.__new__(p.World), self.git("rev-parse", "HEAD", cwd=self.repo)
        self.assertEqual((w.only_here(self.repo, "f", sha), w.only_here(self.repo, "", sha)), ("", ""))
        self.assertIn("isn't committed", w.only_here(self.repo, "nope", sha))
        with open(os.path.join(self.repo, "f"), "a") as f:
            f.write("edited")
        self.assertIn("has changes", w.only_here(self.repo, "f", sha))
        self.assertIn("has changes", w.only_here(self.repo, "", sha))
        self.commit("two")
        self.assertIn("has changes", w.only_here(self.repo, "f", sha))    # committed since, but not in that commit
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("private/\n")
        os.makedirs(os.path.join(self.repo, "private"))
        open(os.path.join(self.repo, "private", "plan.md"), "w").close()
        self.assertEqual(w.private(self.repo, "Review private/plan.md."), "private/plan.md")
        self.assertEqual(w.private(self.repo, "Review f and docs/plan.md, e.g. ../x"), "")

    def test_a_listening_process_in_the_checkout_is_found(self):
        code = "import socket,sys; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); print(1, flush=True); sys.stdin.read()"
        self.assertFalse(p.serves_from(self.repo))
        c = subprocess.Popen([sys.executable, "-c", code], cwd=self.repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            c.stdout.readline()
            self.assertTrue(p.serves_from(os.path.realpath(self.repo)))
            self.assertFalse(p.serves_from(self.d + "/other"))
        finally:
            c.stdin.close()
            c.stdout.close()
            c.wait()


class RouteInfo(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        base = os.path.join(self.home, ".t3", "userdata")
        os.makedirs(base)
        self.env = mock.patch.dict(os.environ, {"T3CODE_HOME": os.path.join(self.home, ".t3")})
        self.env.start()
        self.addCleanup(self.env.stop)
        con = sqlite3.connect(os.path.join(base, "statev2.sqlite"))
        con.execute("CREATE TABLE projection_projects (project_id, workspace_root, deleted_at, archived_at)")
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id, payload_json)")
        for pid, rel, main in (("p-tree", "a", False), ("p-main", "shop-main", True), ("p-scratch", ".t3/scratch", None),
                               ("p-gone", "gone", None)):
            root = os.path.join(self.home, rel)
            if main is not None:
                os.makedirs(root)
                (os.makedirs if main else lambda x: open(x, "w").close())(os.path.join(root, ".git"))
            con.execute("INSERT INTO projection_projects VALUES (?, ?, NULL, NULL)", (pid, root))
        con.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id, payload_json)")
        con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('t1', ?)",
                    (json.dumps({"nativeThreadRef": {"nativeId": "sess-1"}}),))
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', ?)", (json.dumps(
            {"projectId": "p-main", "worktreePath": None, "modelSelection": {"instanceId": "codex"}}),))
        con.commit()
        con.close()

    def test_projects_and_the_main_folder_wins(self):
        r = p.route_info(self.home, git=lambda *a, **k: (0, "git@github.com:Ada/Shop.git\n", ""))
        self.assertEqual((r["projects"], r["scratch"]), ({"github.com/ada/shop": "p-main"}, "p-scratch"))

    def test_only_folders_on_machines_are_named_as_origins(self):
        for url, want in (("https://x:sekret@github.com/ada/shop.git", []), ("git@github.com:ada/shop.git", []),
                          ("ada@100.64.0.1:/home/ada/shop", ["ada@100.64.0.1:/home/ada/shop"])):
            r = p.route_info(self.home, git=lambda *a, **k: (0, url + "\n", ""))
            self.assertEqual(list(r["clones"]), want)
            self.assertNotIn("sekret", json.dumps(r))

    def test_logins_never_show_a_value(self):
        with open(os.path.join(self.home, ".t3", "userdata", "settings.json"), "w") as f:
            json.dump({"providerInstances": {"pool": {"driver": "claudeAgent", "environment": [
                {"name": "ANTHROPIC_AUTH_TOKEN", "value": "sekret"}]}, "off": {"driver": "codex", "enabled": False}}}, f)
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent"})
        os.makedirs(os.path.join(self.home, ".codex"))
        with open(os.path.join(self.home, ".codex", "auth.json"), "w") as f:
            self.assertNotIn("codex", p.ready_logins(self.home, env={}))
            f.write("{}")
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent", "codex": "codex"})
        path = os.path.join(self.home, ".codex", "auth.json")       # refused by the provider: no start goes there until it changes
        os.makedirs(os.path.join(self.home, ".sharedbox"), exist_ok=True)
        with open(os.path.join(self.home, ".sharedbox", "signed-out.json"), "w") as f:
            json.dump({path: f"{os.stat(path).st_mtime_ns}:2"}, f)
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent"})
        with open(path, "a") as f:
            f.write(" ")
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent", "codex": "codex"})
        self.assertNotIn("sekret", json.dumps(p.route_info(self.home, git=lambda *a, **k: (1, "", ""))))

    def test_worker_advertises_only_model_ids_and_check_result(self):
        cache = os.path.join(self.home, ".t3", "caches")
        os.makedirs(cache)
        with open(os.path.join(cache, "codex.json"), "w") as f:
            json.dump({"instanceId": "codex", "driver": "codex", "checkedAt": "2026-12-29T07:22:55.000Z",
                       "status": "ready", "auth": {"status": "authenticated", "type": "apiKey", "email": "private"},
                       "message": "private", "models": [{"slug": "m", "name": "private", "aliases": ["alias", "a@b"]}]}, f)
        bills = {"codex": "subscription"}
        checks = p.provider_checks(self.home, {"codex": "codex"}, bills)
        self.assertEqual(bills["codex"], "api_key")
        self.assertEqual(checks, {"codex": {"ok": True, "models": ["alias", "m"],
                                            "at": p.sbbalance.iso_time("2026-12-29T07:22:55Z")}})
        self.assertEqual(p.provider_checks(self.home, {"codex": "claudeAgent"}, {}), {})

    def test_caller_thread(self):
        self.assertEqual((p.thread_of_session(self.home, "sess-1"), p.thread_of_session(self.home, "x")), ("t1", ""))
        t = p.caller_thread(self.home, "t1")
        self.assertEqual(t["id"], "t1")
        self.assertEqual((t["root"], t["worktree"], t["model"]), (os.path.join(self.home, "shop-main"), "", {"instanceId": "codex"}))
        self.assertIsNone(p.caller_thread(self.home, "nope"))
        self.assertIsNone(p.caller_thread(self.home, ""))

    def test_prepare_only_takes_a_cloneable_project_for_a_known_machine(self):
        w = mock.Mock(boxes={"birchbox": "1", "oakbox": "2"}, home=self.home, here=lambda: "birchbox")
        got = []

        def remote(dest, req):
            got.append(req)
            return {"ok": True, "results": [{"name": "shop", "state": "cloned", "t3": True}]}
        self.assertTrue(p.route_prepare(w, "oakbox", {"url": URL}, remote))
        self.assertEqual(got, [{"projects": [{"name": "shop", "url": URL}]}])
        self.assertIn("shop is on oakbox now", p.read_log(self.home)[-1]["why"])
        self.assertNotIn("cant", p.with_state(self.home)(dict))
        self.assertFalse(p.route_prepare(w, "oakbox", {"url": URL}, lambda *a: {"results": [{"note": "a different repo"}]}))
        self.assertEqual(p.with_state(self.home)(dict)["cant_why"], {"oakbox:github.com/ada/shop": "a different repo"})
        self.assertIsNone(p.route_prepare(w, "laptop", {"url": URL}, remote))
        self.assertIsNone(p.route_prepare(w, "oakbox", {"url": "/srv/x"}, remote))


if __name__ == "__main__":
    unittest.main()
