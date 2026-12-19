"""Agent balancing (lib/sbbalance.py): thresholds, hysteresis, the pick, the T3 hook, and the hook's install; the
weekly clean's `box run` mirror pruning (lib/sbweekly.py). Stdlib only, no /proc, network or T3:
    python3 -m unittest tests.test_balance -v"""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbbalance as b  # noqa: E402
import sbweekly  # noqa: E402

GB = 1 << 30
DAY = 86400
TH = b.thresholds({}, 8, 32 * GB)
CALM = {"mem_psi": 0.0, "load_per_core": 0.2, "free_gb": 20.0, "agents": 3, "ncpu": 8, "mem_total": 32 * GB}


def sbtestenv_sb():
    import sbcommon
    return sbcommon


def sig(**kw):
    return {**CALM, **kw}


class Thresholds(unittest.TestCase):
    def test_defaults_scale_with_the_machine(self):
        self.assertEqual(TH, {"mem_psi": 10.0, "load_per_core": 1.5, "min_free_gb": 3.2, "max_agents": 24})
        self.assertEqual(b.thresholds({}, 2, 8 * GB)["min_free_gb"], 2.0)            # at least 2 GB
        self.assertEqual(b.thresholds({"BALANCE_MAX_AGENTS": "5", "BALANCE_MIN_FREE_GB": "6", "BALANCE_MEM_PSI": "x"},
                                      8, 32 * GB), {"mem_psi": 10.0, "load_per_core": 1.5, "min_free_gb": 6.0,
                                                    "max_agents": 5})

    def test_each_signal_and_zero_turns_one_off(self):
        self.assertEqual(b.struggle_reasons(CALM, TH), [])
        self.assertEqual(b.struggle_reasons(sig(mem_psi=12), TH), ["memory pressure 12%"])
        self.assertEqual(b.struggle_reasons(sig(load_per_core=2.5), TH), ["load 2.5 per core"])
        self.assertEqual(b.struggle_reasons(sig(free_gb=1.5), TH), ["1.5 GB of memory free"])
        self.assertEqual(b.struggle_reasons(sig(agents=30), TH), ["30 agents running"])
        self.assertEqual(b.struggle_reasons(sig(agents=30), {**TH, "max_agents": 0}), [])
        self.assertEqual(b.struggle_reasons({"mem_psi": None, "agents": None}, TH), [])  # unknown: not judged

    def test_off_switch(self):
        self.assertTrue(b.enabled({}))
        self.assertFalse(b.enabled({"BALANCE": "0"}))


class Hysteresis(unittest.TestCase):
    def step(self, prev, s, t, boot="b1"):
        return b.update_state(prev, s, TH, t, 0.7, 10, boot)

    def test_struggles_at_once_and_recovers_only_after_ten_calm_minutes(self):
        st = self.step({}, CALM, 0)
        self.assertFalse(st["struggling"])
        st = self.step(st, sig(load_per_core=2.0), 60)
        self.assertEqual((st["struggling"], st["since"], st["why"]), (True, 60, ["load 2 per core"]))
        st = self.step(st, sig(load_per_core=1.2), 120)    # under the threshold, but over 0.7 of it: still struggling
        self.assertEqual((st["struggling"], st["calm_since"], st["why"]), (True, None, ["load 1.2 per core (near its limit)"]))
        st = self.step(st, CALM, 180)                       # calm from here
        self.assertEqual((st["struggling"], st["calm_since"], st["since"]), (True, 180, 60))
        st = self.step(st, CALM, 180 + 9 * 60)
        self.assertEqual((st["struggling"], st["why"]), (True, ["back under its limits for 9 of 10 minutes"]))
        st = self.step(st, sig(load_per_core=1.6), 180 + 9 * 60 + 30)   # a spike resets the calm clock
        self.assertIsNone(st["calm_since"])
        t = 180 + 9 * 60 + 60
        for i in range(10):
            st = self.step(st, CALM, t + i * 60)
        self.assertTrue(st["struggling"])
        st = self.step(st, CALM, t + 600)
        self.assertEqual((st["struggling"], st["why"]), (False, []))

    def test_free_memory_needs_headroom_to_count_as_calm(self):
        st = self.step({}, sig(free_gb=3.0), 0)
        self.assertTrue(st["struggling"])
        st = self.step(st, sig(free_gb=4.0), 10)            # over 3.2 but under 3.2 / 0.7
        self.assertIsNone(st["calm_since"])
        st = self.step(st, sig(free_gb=5.0), 20)
        self.assertEqual(st["calm_since"], 20)

    def test_stale_reboot_and_clock_jump_judge_the_current_sample_alone(self):
        hot = self.step({}, sig(load_per_core=3.0), 1000)
        self.assertTrue(hot["struggling"])
        later = self.step(hot, CALM, 1000 + DAY)                  # nobody asked for a day: not "still struggling"
        self.assertEqual((later["struggling"], later["why"]), (False, []))
        self.assertFalse(self.step(hot, CALM, 1100, boot="b2")["struggling"])     # rebooted since
        self.assertFalse(self.step(hot, CALM, 500)["struggling"])                 # clock went back
        self.assertFalse(self.step({**hot, "calm_since": 99999}, CALM, 1100)["struggling"])
        self.assertTrue(self.step(hot, CALM, 1100)["struggling"])                 # same boot, recent: hysteresis
        again = self.step(hot, sig(mem_psi=20), 1000 + DAY)       # stale but hot now: why is today's numbers
        self.assertEqual((again["since"], again["why"]), (1000 + DAY, ["memory pressure 20%"]))
        self.assertTrue(self.step(hot, CALM, 1100, boot="")["struggling"])        # boot id unreadable: kept


class Peers(unittest.TestCase):
    def test_peer_signals_new_old_and_junk(self):
        new = b.peer_signals({"ncpu": 4, "load1": 6, "psi_mem": 12.5, "mem_avail_b": 2 * GB, "mem_total_b": 16 * GB,
                              "agents": 7})
        self.assertEqual(new, {"mem_psi": 12.5, "load_per_core": 1.5, "free_gb": 2.0, "agents": 7, "ncpu": 4,
                               "mem_total": 16 * GB})
        self.assertEqual(b.peer_signals({"ncpu": 4, "load1": 9, "load5": 2})["load_per_core"], 0.5)  # load5 wins
        old = b.peer_signals({"ncpu": 8, "load1": 1, "mem": 75, "mem_total_b": 16 * GB})
        self.assertEqual((old["mem_psi"], old["free_gb"], old["agents"]), (None, 4.0, None))
        self.assertIsNone(b.peer_signals({"ncpu": "8"}))
        self.assertIsNone(b.peer_signals(None))
        odd = b.peer_signals({"ncpu": 8, "load1": "x", "mem_total_b": "big", "agents": True})
        self.assertEqual((odd["load_per_core"], odd["free_gb"], odd["agents"]), (0.0, None, None))

    def test_env_map_by_label_or_url_and_only_reachable(self):
        envs = [{"environmentId": "e-oak", "label": "oakbox", "urls": ["http://oakbox.example.net:3773"],
                 "status": "reachable"},
                {"environmentId": "e-elm", "label": "Elm laptop", "urls": ["http://100.64.0.3:3773"]},
                {"environmentId": "e-ash", "label": "ashbox", "status": "unreachable"},
                {"environmentId": "e-x", "label": "phone"}, "junk"]
        self.assertEqual(b.env_map(envs, {"oakbox": "100.64.0.2", "elmbox": "100.64.0.3", "ashbox": "100.64.0.4"}),
                         {"oakbox": "e-oak", "elmbox": "e-elm"})
        self.assertEqual(b.env_map(None, {"oakbox": "100.64.0.2"}), {})

    def test_choose(self):
        peers = [{"name": "oakbox", "score": 3.0, "signals": CALM, "env": "e-oak"},
                 {"name": "elmbox", "score": 6.0, "signals": sig(mem_psi=30), "env": "e-elm"},   # struggling too
                 {"name": "ashbox", "score": 9.0, "signals": CALM, "env": ""},                   # no T3 link
                 {"name": "pinebox", "score": 0.0, "signals": CALM, "env": "e-pine"}]            # no room
        self.assertEqual(b.choose("birchbox", False, peers, {}), ("birchbox", None))
        self.assertEqual(b.choose("birchbox", True, peers, {})[0], "oakbox")
        self.assertEqual(b.choose("birchbox", True, peers[1:], {}), ("birchbox", None))

    def test_peers_are_judged_by_their_own_size(self):
        small = {"mem_psi": 0, "load_per_core": 0.1, "free_gb": 2.5, "agents": 7, "ncpu": 4, "mem_total": 16 * GB}
        big = {"mem_psi": 0, "load_per_core": 0.1, "free_gb": 2.5, "agents": 7, "ncpu": 32, "mem_total": 128 * GB}
        self.assertEqual(b.peer_reasons({}, small), [])                       # 2.5 GB free of 16 is fine for it
        self.assertEqual(b.peer_reasons({}, big), ["2.5 GB of memory free"])  # of 128 it isn't (needs 12.8)
        self.assertEqual(b.peer_reasons({}, {**small, "agents": 12}), ["12 agents running"])   # 3 per core of 4
        self.assertEqual(b.peer_reasons({}, {**big, "free_gb": 50, "agents": 12}), [])
        peers = [{"name": "smallbox", "score": 2.0, "signals": small, "env": "e-s"},
                 {"name": "bigbox", "score": 20.0, "signals": big, "env": "e-b"}]
        self.assertEqual(b.choose("birchbox", True, peers, {})[0], "smallbox")

    def test_pick_text(self):
        p = {"here": "birchbox", "struggling": True, "why": ["load 2.5 per core"], "pick": "oakbox",
             "environmentId": "e-oak", "signals": {**CALM, "load_per_core": 2.5},
             "peers": [{"name": "oakbox", "score": 3.0, "env": "e-oak", "why": "", "struggling": []},
                       {"name": "elmbox", "score": 1.0, "env": "", "why": "", "struggling": []}]}
        t = b.pick_text(p)
        self.assertIn("birchbox is struggling: load 2.5 per core", t)
        self.assertIn("on oakbox: T3 environmentId e-oak", t)
        self.assertIn("elmbox: no T3 link from here", t)
        self.assertIn("has room", b.pick_text({**p, "struggling": False}))


def mem_store(d):
    return lambda fn: fn(d)


class Hook(unittest.TestCase):
    BUSY = {"here": "birchbox", "struggling": True, "why": ["memory pressure 20%"], "pick": "oakbox",
            "environmentId": "e-oak"}

    def ev(self, tool="mcp__t3-code__delegate_task", session="s1", **inp):
        return {"session_id": session, "tool_name": tool,
                "tool_input": inp or {"task": "do it", "isolation": "worktree"}}

    def test_refuses_once_per_session_and_tool_then_lets_it_run_here(self):
        seen = {}
        why = b.hook_decide(self.ev(), lambda: self.BUSY, mem_store(seen), 1000)
        self.assertIn('target.environmentId "e-oak"', why)
        self.assertIn("birchbox is struggling right now (memory pressure 20%)", why)
        self.assertIn("push it first", why)
        reworded = self.ev(task="do it, but differently", isolation="worktree", title="new")
        self.assertIsNone(b.hook_decide(reworded, lambda: self.BUSY, mem_store(seen), 1010))  # the agent's choice
        self.assertIsNone(b.hook_decide(self.ev(), lambda: self.BUSY, mem_store(seen), 1020))  # a 2nd/3rd delegate too
        self.assertIsNotNone(b.hook_decide(self.ev(session="s2"), lambda: self.BUSY, mem_store(seen), 1020))
        self.assertIsNotNone(b.hook_decide(self.ev(), lambda: self.BUSY, mem_store(seen), 1020 + b.RETRY_WINDOW + 1))

    def test_passes_without_asking_when_the_call_cant_or_needn_t_move(self):
        never = lambda: self.fail("pick_fn must not run")  # noqa: E731
        for inp in ({"task": "x"}, {"task": "x", "isolation": "shared"},                  # T3's default: this checkout
                    {"task": "x", "isolation": "worktree", "target": {"environmentId": "e-elm"}}):
            self.assertIsNone(b.hook_decide(self.ev(**inp), never, mem_store({}), 0), inp)
        launch = "mcp__t3-code__t3_thread_launch"
        self.assertIsNone(b.hook_decide(self.ev(launch, title="t", environmentId="e"), never, mem_store({}), 0))
        self.assertIsNone(b.hook_decide(self.ev(launch, title="t", workspaceStrategy={
            "type": "existing_worktree", "worktreePath": "/x"}), never, mem_store({}), 0))
        self.assertIsNone(b.hook_decide(self.ev("mcp__t3-code__create_threads", threads=[{"prompt": "a"}]), never,
                                        mem_store({}), 0))                                  # "in this checkout"
        self.assertIsNone(b.hook_decide(self.ev("mcp__t3-code__t3_thread_list"), never, mem_store({}), 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: {**self.BUSY, "struggling": False}, mem_store({}), 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: {**self.BUSY, "pick": "birchbox"}, mem_store({}), 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: None, mem_store({}), 0))

    def test_new_thread_field(self):
        why = b.hook_decide(self.ev("mcp__t3-code__t3_thread_launch", title="t",
                                    workspaceStrategy={"type": "worktree", "baseRef": "origin/main"}),
                            lambda: self.BUSY, mem_store({}), 0)
        self.assertIn('with environmentId "e-oak"', why)
        self.assertIn("push the commits", why)

    def test_concurrent_hooks_keep_every_refusal(self):
        import threading
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        store = b.locked_store(os.path.join(home, ".sharedbox", "balance-hook.json"))

        def add(k):
            def fn(seen):
                n = dict(seen)
                time.sleep(0.005)        # read-modify-write with a gap: without the lock, entries get lost
                seen.clear()
                seen.update(n, **{k: 1.0})
            store(fn)
        ts = [threading.Thread(target=add, args=(f"s{i}:delegate_task",)) for i in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        with open(os.path.join(home, ".sharedbox", "balance-hook.json")) as f:
            self.assertEqual(len(json.load(f)), 12)

    def test_run_hook_prints_a_deny_and_never_fails_closed(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        orig = b.pick
        self.addCleanup(setattr, b, "pick", orig)
        b.pick = lambda *a, **k: self.BUSY
        out = io.StringIO()
        sys.stdout, real = out, sys.stdout
        try:
            b.run_hook(sbtestenv_sb(), {}, "alice", home, io.StringIO(json.dumps(self.ev())))
            first = out.getvalue()
            b.run_hook(sbtestenv_sb(), {}, "alice", home, io.StringIO(json.dumps(self.ev())))
            second = out.getvalue()[len(first):]
            b.run_hook(sbtestenv_sb(), {}, "alice", home, io.StringIO("{not json"))
            b.pick = lambda *a, **k: 1 / 0
            b.run_hook(sbtestenv_sb(), {}, "alice", home, io.StringIO(json.dumps(self.ev(session="s9"))))
            b.run_hook(sbtestenv_sb(), {"BALANCE": "0"}, "alice", home, io.StringIO(json.dumps(self.ev(session="s8"))))
        finally:
            sys.stdout = real
        d = json.loads(first)["hookSpecificOutput"]
        self.assertEqual((d["hookEventName"], d["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertEqual(out.getvalue(), first)       # the retry, bad input, an error and "off" print nothing
        self.assertEqual(second, "")

    def test_matcher_covers_the_movable_tools_only(self):
        import re
        rx = re.compile(b.HOOK_MATCHER)
        for t in ("mcp__t3-code__delegate_task", "mcp__t3__t3_thread_launch"):
            self.assertTrue(rx.fullmatch(t), t)
        for t in ("mcp__t3-code__t3_thread_list", "mcp__t3-code__create_threads", "Bash"):
            self.assertFalse(rx.fullmatch(t), t)


class Envs(unittest.TestCase):
    def test_a_failed_read_is_not_cached(self):
        import types
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        sb = sbtestenv_sb()
        calls = []

        def run(code, out):
            def f(*a, **k):
                calls.append(1)
                return types.SimpleNamespace(returncode=code, stdout=out)
            return f
        good = [{"environmentId": "e-oak", "label": "oakbox"}]
        self.assertEqual(b.t3_envs(sb, home, 1000, run=run(1, ""))[0], [])          # T3 not answering
        self.assertFalse(os.path.exists(os.path.join(home, b.ENVS_REL)))
        self.assertEqual(b.t3_envs(sb, home, 1001, run=run(0, json.dumps(good)))[0], good)   # tried again at once
        self.assertEqual(b.t3_envs(sb, home, 1002, run=run(0, "[]"))[0], good)     # cached for ENVS_TTL
        self.assertEqual(len(calls), 2)
        later = 1001 + b.ENVS_TTL + 1
        self.assertEqual(b.t3_envs(sb, home, later, run=run(0, "not json"))[0], good)  # failure: last good list
        self.assertEqual(b.t3_envs(sb, home, later + 1, run=run(0, "[]"))[0], [])      # and asked again next time
        self.assertLessEqual(b.ENVS_TTL, 600)                                          # reachability: minutes


class HookInstall(unittest.TestCase):
    def setUp(self):
        import sbhooks
        self.h = sbhooks
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        self.path = os.path.join(self.home, ".claude", "settings.json")

    def add_both(self):
        self.h.add_pretool_hook(self.home, "guard-hook-added", "Bash", self.h.GUARD_HOOK)
        self.h.add_pretool_hook(self.home, "balance-hook-added", b.HOOK_MATCHER, self.h.BALANCE_HOOK,
                                same=("box _balance-hook",))

    def pre(self):
        with open(self.path) as f:
            return json.load(f)["hooks"]["PreToolUse"]

    def test_merged_into_existing_settings_once_and_removed_again(self):
        os.makedirs(os.path.dirname(self.path))
        mine = {"matcher": "Edit", "hooks": [{"type": "command", "command": "my-lint"}]}
        with open(self.path, "w") as f:
            json.dump({"theme": "dark", "hooks": {"PreToolUse": [mine], "Stop": [{"hooks": []}]}}, f)
        self.add_both()
        self.add_both()
        self.assertEqual([(g["matcher"], g["hooks"][0]["command"]) for g in self.pre()],
                         [("Edit", "my-lint"), ("Bash", self.h.GUARD_HOOK), (b.HOOK_MATCHER, self.h.BALANCE_HOOK)])
        self.assertEqual(self.h.remove_ours(self.home), 2)
        with open(self.path) as f:
            cfg = json.load(f)
        self.assertEqual((cfg["theme"], cfg["hooks"]["PreToolUse"], cfg["hooks"]["Stop"]), ("dark", [mine], [{"hooks": []}]))
        self.assertEqual(self.h.remove_ours(self.home), 0)
        self.add_both()                                              # reinstalled: the marks went with the hooks
        self.assertEqual(len(self.pre()), 3)

    def test_an_older_spelling_counts_and_a_broken_file_is_left_alone(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"hooks": {"PreToolUse": [{"matcher": "x", "hooks": [{"command": "box _balance-hook"}]}]}}, f)
        self.add_both()
        self.assertEqual(len(self.pre()), 2)                        # the guard added, the balance hook not twice
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(self.h.remove_ours(self.home), 0)
        with open(self.path) as f:
            self.assertEqual(f.read(), "{not json")

    def test_a_symlinked_settings_file_stays_a_symlink(self):
        dot = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dot)
        target = os.path.join(dot, "settings.json")
        with open(target, "w") as f:
            json.dump({"model": "x"}, f)
        os.makedirs(os.path.dirname(self.path))
        os.symlink(target, self.path)
        self.add_both()
        self.assertTrue(os.path.islink(self.path))
        with open(target) as f:
            self.assertEqual(len(json.load(f)["hooks"]["PreToolUse"]), 2)
        self.h.remove_ours(self.home)
        self.assertTrue(os.path.islink(self.path))
        with open(target) as f:
            self.assertEqual(json.load(f)["hooks"]["PreToolUse"], [])

    def test_the_hook_command_fails_open_and_still_refuses(self):
        """A `box` without _balance-hook (an older version put back) exits 2, which Claude Code reads as "block":
        the command itself turns any failure into exit 0. A refusal (JSON on stdout, exit 0) still gets through."""
        import subprocess
        fake = os.path.join(self.home, "box")
        for script, out in (("echo 'invalid choice' >&2; exit 2", ""),
                            ("echo '{\"hookSpecificOutput\": {}}'; exit 0", '{"hookSpecificOutput": {}}')):
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n" + script + "\n")
            os.chmod(fake, 0o755)
            cmd = self.h.BALANCE_HOOK.replace(self.h.BALANCE_HOOK_OLD.split()[0], fake)
            r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (0, out, ""))

    def test_the_old_failing_closed_spelling_is_upgraded_in_place(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"hooks": {"PreToolUse": [{"matcher": b.HOOK_MATCHER, "hooks": [
                {"type": "command", "command": self.h.BALANCE_HOOK_OLD}]}]}}, f)
        os.makedirs(os.path.join(self.home, ".sharedbox"))
        open(os.path.join(self.home, ".sharedbox", "balance-hook-added"), "w").close()   # added long ago
        self.assertTrue(self.h.replace_command(self.home, self.h.BALANCE_HOOK_OLD, self.h.BALANCE_HOOK))
        self.assertEqual(self.pre()[0]["hooks"][0]["command"], self.h.BALANCE_HOOK)
        self.assertFalse(self.h.replace_command(self.home, self.h.BALANCE_HOOK_OLD, self.h.BALANCE_HOOK))
        self.assertEqual(self.h.remove_ours(self.home), 1)                             # uninstall still finds it

    def test_box_and_skel_use_the_same_absolute_commands(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "share", "skel", ".claude", "settings.json")) as f:
            skel = json.load(f)["hooks"]["PreToolUse"]
        got = [(g["matcher"], g["hooks"][0]["command"]) for g in skel]
        self.assertIn((b.HOOK_MATCHER, self.h.BALANCE_HOOK), got)
        self.assertIn(("Bash", self.h.GUARD_HOOK), got)
        self.assertTrue(self.h.BALANCE_HOOK.startswith("/"))
        with open(os.path.join(root, "lib", "box")) as f:
            src = f.read()
        self.assertIn("GUARD_HOOK = sbhooks.GUARD_HOOK", src)
        self.assertIn("BALANCE_HOOK = sbhooks.BALANCE_HOOK", src)
        with open(os.path.join(root, "uninstall.sh")) as f:
            self.assertIn("sbhooks.py remove", f.read())


def touch(path, age_days=0, data="x" * 100):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(data)
    if age_days:
        t = time.time() - age_days * DAY
        os.utime(path, (t, t))


def age_tree(path, days):
    t = time.time() - days * DAY
    for d, dirs, files in os.walk(path):
        for n in files:
            os.utime(os.path.join(d, n), (t, t), follow_symlinks=False)
    for d, dirs, files in sorted(os.walk(path), key=lambda x: -len(x[0])):
        os.utime(d, (t, t))


class Mirrors(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        self.base = os.path.join(self.home, ".sharedbox", "mirror")

    def mirror(self, name, days, stamp_days=None):
        p = os.path.join(self.base, name)
        touch(os.path.join(p, "src", "a.py"))
        touch(os.path.join(p, ".git", "HEAD"))          # synced with --git: still only a copy
        age_tree(p, days)
        if stamp_days is not None:
            touch(p + ".used", stamp_days)
            touch(p + ".prep", stamp_days)
        return p

    def test_unused_ones_go_with_their_stamps_used_and_in_use_ones_stay(self):
        old = self.mirror("app-0123456789", 10)
        stamped_old = self.mirror("web-aaaaaaaaaa", 1, stamp_days=9)   # files read recently, stamp old: tree wins
        recent = self.mirror("api-bbbbbbbbbb", 10, stamp_days=1)        # used by box run yesterday
        busy = self.mirror("cli-cccccccccc", 30)
        odd = os.path.join(self.base, "not-a-mirror")
        touch(os.path.join(odd, "f"), 30)
        orphan = os.path.join(self.base, "gone-dddddddddd.prep")
        touch(orphan, 30)
        got = sorted(p for p, _ in sbweekly.mirror_targets(self.home, 7, in_use={os.path.join(busy, "src")}))
        self.assertEqual(got, sorted([old, orphan]))
        self.assertNotIn(stamped_old, got)
        self.assertNotIn(recent, got)
        self.assertEqual(sbweekly.mirror_targets(self.home, 0), [])
        rows = sbweekly.mirror_pass(self.home, {"mirror_keep_days": 7}, False, {os.path.join(busy, "src")})
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(busy) and os.path.exists(recent) and os.path.exists(odd))
        self.assertTrue(all(r["reason"] == sbweekly.MIRROR_REASON and r["reason"] in sbweekly.REASONS for r in rows))
        self.assertGreater(sum(r["bytes"] for r in rows), 0)

    def test_rechecked_right_before_deleting(self):
        p = self.mirror("app-0123456789", 20, stamp_days=20)
        rows = sbweekly.mirror_pass(self.home, {"mirror_keep_days": 7}, False, set(),
                                    paths_now=lambda: {os.path.join(p, "src")})   # a box run started meanwhile
        self.assertEqual(rows, [])
        self.assertTrue(os.path.exists(p) and os.path.exists(p + ".used"))
        link = os.path.join(self.home, "work")                    # in use through a symlinked path
        os.symlink(p, link)
        self.assertEqual(sbweekly.mirror_targets(self.home, 7, in_use={os.path.join(link, "src")}), [])
        rows = sbweekly.mirror_pass(self.home, {"mirror_keep_days": 7}, False, set(), paths_now=lambda: set())
        self.assertFalse(os.path.exists(p) or os.path.exists(p + ".used") or os.path.exists(p + ".prep"))
        self.assertEqual(len(rows), 3)

    def test_stamps_go_with_an_old_mirror(self):
        p = self.mirror("app-0123456789", 20, stamp_days=20)
        got = sorted(x for x, _ in sbweekly.mirror_targets(self.home, 7))
        self.assertEqual(got, sorted([p, p + ".prep", p + ".used"]))

    def test_never_through_a_symlink_or_outside_the_mirror_folder(self):
        real = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, real)
        touch(os.path.join(real, "keep.txt"), 30)
        os.makedirs(self.base)
        os.symlink(real, os.path.join(self.base, "app-0123456789"))
        self.assertEqual(sbweekly.mirror_targets(self.home, 7), [])
        self.assertEqual(sbweekly.mirror_safe(os.path.join(self.base, "app-0123456789"), self.home),
                         "reached through a symlink")
        self.assertEqual(sbweekly.mirror_safe(os.path.join(self.home, "app-0123456789"), self.home),
                         "not a box run copy")
        shutil.rmtree(self.home)
        os.makedirs(os.path.join(self.home, ".sharedbox"))
        os.symlink(real, self.base)                                   # the mirror folder itself a symlink
        self.assertEqual(sbweekly.mirror_targets(self.home, 7), [])
        self.assertTrue(os.path.exists(os.path.join(real, "keep.txt")))

    def test_plan_reads_the_setting(self):
        self.assertEqual(sbweekly.plan_from({}, False)["mirror_keep_days"], 7.0)
        self.assertEqual(sbweekly.plan_from({"MIRROR_KEEP_DAYS": "0"}, False)["mirror_keep_days"], 0.0)
        self.assertEqual(sbweekly.plan_from({"MIRROR_KEEP_DAYS": "x"}, False)["mirror_keep_days"], 7.0)


if __name__ == "__main__":
    unittest.main()
