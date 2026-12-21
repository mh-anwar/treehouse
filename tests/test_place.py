"""Session placement (lib/sbplace.py): where a new thread or delegate starts, the rewritten call, what keeps work here,
and that no failure ever stops a start. Stdlib only, no network, SSH or T3:
    python3 -m unittest tests.test_place -v"""

import io
import json
import os
import subprocess
import sys
import tempfile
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
        self.ties, self.is_warm, self.hot, self.jobs, self.asked = "", False, False, [], []
        self.__dict__.update(kw)

    def here(self): return "birchbox"
    def thread(self, session): return self.th
    def project_root(self, pid): return ROOT
    def struggling(self): return self.hot
    def speeds(self): return {}
    def envs(self): return self.links
    def infos(self, names): return {n: self.info[n] for n in names if n in self.info}
    def background(self, *a, stdin=None): self.jobs.append((a, stdin))
    def dest(self, name): return name
    def checkout_ties(self, root): return self.ties
    def tracked(self, root, rel): return rel != "notes.md"
    def is_dir(self, path): return True
    def warm(self, root): return self.is_warm
    def empty(self, path): return True

    def numbers(self, here, skip):
        self.asked.append(skip)
        return [{"name": n, "data": self.data.get(n)} for n in self.boxes if n not in skip]

    def git_facts(self, root, ref="HEAD"):
        return self.facts(ref) if callable(self.facts) else self.facts


class Place(unittest.TestCase):
    def setUp(self):
        self.state, self.log = {}, []

    def go(self, w=None, tool="delegate_task", session="s1", now=1000.0, mode="bypassPermissions", **inp):
        if tool == "delegate_task":
            inp = {"task": "Fix the cart", "isolation": "worktree", **inp}
        elif tool == "t3_thread_launch":
            inp = {"title": "Cart", "message": "Fix the cart", **inp}
        ev = {"session_id": session, "tool_name": "mcp__t3-code__" + tool, "tool_input": inp, "permission_mode": mode}
        entry, out = p.place(ev, w or FakeWorld(), lambda fn: fn(self.state), self.log, now)
        if entry:
            self.log.append(entry)
        return entry, out

    def stays(self, why, w=None, **kw):
        e, out = self.go(w, **kw)
        self.assertIsNone(out, e)
        self.assertEqual(e["to"], "birchbox")
        self.assertIn(why, e["why"])

    # ---- where

    def test_two_starts_on_a_calm_small_machine_go_to_the_idle_big_one(self):
        """The incident this exists for: 8 calm cores took both sessions while 24 sat idle."""
        self.assertEqual([self.go(task=f"job {i}")[0]["to"] for i in range(2)], ["oakbox", "oakbox"])

    def test_many_starts_in_a_row_spread(self):
        to = [self.go(task=f"job {i}", now=1000.0 + i)[0]["to"] for i in range(24)]
        self.assertEqual(set(to), {"oakbox", "elmbox", "birchbox"})
        self.assertGreater(to.count("oakbox"), to.count("elmbox"))
        self.assertGreater(to.count("elmbox"), to.count("birchbox"))

    def test_starts_fade_from_the_count(self):
        log = [{"ts": 0, "to": "oakbox"}, {"ts": 0, "to": "oakbox", "n": 3}, {"ts": 0, "to": ""}]
        self.assertEqual(p.pending(log, 100), {"oakbox": 4.0})
        self.assertAlmostEqual(p.pending(log, 390)["oakbox"], 2.0)
        self.assertEqual(p.pending(log, 700), {})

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

    def test_installed_dependencies_are_only_left_when_this_machine_is_filling_up(self):
        w = FakeWorld(is_warm=True)
        self.stays("dependencies", w, isolation="shared", role="review")
        self.assertEqual(self.go(w, task="own checkout")[0]["to"], "oakbox")        # installs anew either way
        w.data["birchbox"] = box(8, load1=5, load5=5)
        self.assertEqual(self.go(w, isolation="shared", role="review", task="b")[0]["to"], "oakbox")

    # ---- the rewritten call

    def test_delegate(self):
        _, out = self.go(title="Cart", target={"model": "big-model"}, task=f"See {TREE}/src/cart.py and {ROOT}/README.md.")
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
        for mode, moved in (("bypassPermissions", True), ("default", False)):   # Codex: only where nobody is asked
            _, out = p.place({**ev, "permission_mode": mode}, FakeWorld(), lambda fn: fn({}), [], 1.0)
            self.assertEqual(bool(out) and out["permissionDecision"] == "allow", moved)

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
        got = self.go(tool="t3_thread_launch", message="b", modelSelection={"instanceId": "claudeAgent", "model": "m"})[1]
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

    def test_a_machine_that_isnt_in_the_list_never_gets_work(self):
        w = FakeWorld(links={"laptop": "e-laptop", "oakbox": "e-oak"})
        self.assertNotIn("e-laptop", {self.go(w, task=str(i))[0]["to"] for i in range(20)})

    def test_text_that_needs_this_machine(self):
        have = {"/home/ada/data/big.csv", "/tmp/shot.png", "/etc/hosts"}
        for text, why in (("Restart the service on oakbox", "names oakbox"), ("What's on this machine?", "this machine"),
                          ("Test http://localhost:3000/cart", "localhost:3000"), ("Load ~/data/big.csv.", "~/data/big.csv"),
                          ("Look at /tmp/shot.png", "/tmp/shot.png")):
            self.assertIn(why, p.text_ties(text, ["birchbox", "oakbox"], "/home/ada", exists=have.__contains__), text)
        for text in ("Add a route /api/cart and see /etc/hosts", "Never use localhost in links", "Fix https://x.dev/home/ada",
                     "the oakboxes page", f"Fix {TREE}/a.py", "and/or", "Read ~/other/none.txt"):
            self.assertEqual(p.text_ties(text, ["birchbox", "oakbox"], "/home/ada", [TREE], have.__contains__), "", text)
        self.stays("names elmbox", task="Deploy to elmbox")
        self.stays("isn't committed", task=f"Follow {TREE}/notes.md")
        self.stays("isn't committed", task="Follow ~/shop/notes.md")

    def test_localize(self):
        self.assertEqual(p.localize(f"cd {TREE} && cat ~/shop/a/b.py; ls {ROOT}. {ROOT}-old/x", [TREE, ROOT], "/home/ada"),
                         f"cd your checkout && cat ./a/b.py; ls your checkout. {ROOT}-old/x")

    def test_commits_only_here_are_fetched_from_this_checkout_when_the_other_machine_can(self):
        only_here = {"url": URL, "sha": SHA, "branch": "", "tip": False}
        w = FakeWorld(facts=only_here)
        w.info["oakbox"]["back"] = ""                                  # it can't reach this machine: the next best can
        e, out = self.go(w)
        self.assertEqual(e["to"], "elmbox")
        self.assertIn(f"git fetch -q ada@birchbox:{TREE} {SHA} && git switch -q --detach {SHA}", out["updatedInput"]["task"])
        got = self.go(FakeWorld(facts=only_here), tool="t3_thread_launch", workspaceStrategy={
            "type": "worktree", "baseRef": "cart"})[1]["updatedInput"]
        self.assertIn(f"ada@birchbox:{ROOT} {SHA}", got["message"])
        self.assertNotIn("baseRef", got["workspaceStrategy"])           # a local name means nothing over there
        w.info["elmbox"]["back"] = ""
        self.stays("only on this machine", w, task="b")
        self.stays("no origin", FakeWorld(facts=None), task="c")

    def test_a_failed_start_runs_here_when_asked_again(self):
        self.assertEqual(self.go(clientRequestId="1")[0]["to"], "oakbox")
        self.stays("asked again after oakbox", clientRequestId="2")
        self.assertEqual(self.go(task="other")[0]["to"], "elmbox")      # nothing more goes to oakbox for a while
        self.assertEqual(self.go(session="s2", now=1000.0 + p.RETRY_WINDOW)[0]["to"], "oakbox")

    def test_not_ours(self):
        self.assertEqual(self.go(tool="t3_thread_list"), (None, None))
        self.stays("isn't one of T3's", FakeWorld(th=None))


class Hook(unittest.TestCase):
    """The process around place(): always an answer in time, never a blocked start."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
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
            self.assertEqual(self.run_hook(place=lambda *a: time.sleep(5)), "")
        self.assertLess(time.monotonic() - t, 2)
        self.assertIn("too long", p.read_log(self.home)[-1]["why"])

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


class Checkout(unittest.TestCase):
    """The git questions, against real repositories."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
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
        self.home = tempfile.mkdtemp()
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

    def test_logins_never_show_a_value(self):
        with open(os.path.join(self.home, ".t3", "userdata", "settings.json"), "w") as f:
            json.dump({"providerInstances": {"pool": {"driver": "claudeAgent", "environment": [
                {"name": "ANTHROPIC_AUTH_TOKEN", "value": "sekret"}]}, "off": {"driver": "codex", "enabled": False}}}, f)
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent"})
        os.makedirs(os.path.join(self.home, ".codex"))
        open(os.path.join(self.home, ".codex", "auth.json"), "w").close()
        self.assertEqual(p.ready_logins(self.home, env={}), {"pool": "claudeAgent", "codex": "codex"})
        self.assertNotIn("sekret", json.dumps(p.route_info(self.home, git=lambda *a, **k: (1, "", ""))))

    def test_caller_thread(self):
        self.assertEqual((p.thread_of_session(self.home, "sess-1"), p.thread_of_session(self.home, "x")), ("t1", ""))
        t = p.caller_thread(self.home, "t1")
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
        self.assertIsNone(p.route_prepare(w, "laptop", {"url": URL}, remote))
        self.assertIsNone(p.route_prepare(w, "oakbox", {"url": "/srv/x"}, remote))


if __name__ == "__main__":
    unittest.main()
