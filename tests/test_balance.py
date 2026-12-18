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
CALM = {"mem_psi": 0.0, "load_per_core": 0.2, "free_gb": 20.0, "agents": 3}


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
    def step(self, prev, s, t):
        return b.update_state(prev, s, TH, t, 0.7, 10)

    def test_struggles_at_once_and_recovers_only_after_ten_calm_minutes(self):
        st = self.step({}, CALM, 0)
        self.assertFalse(st["struggling"])
        st = self.step(st, sig(load_per_core=2.0), 60)
        self.assertEqual((st["struggling"], st["since"], st["why"]), (True, 60, ["load 2 per core"]))
        st = self.step(st, sig(load_per_core=1.2), 120)    # under the threshold, but over 0.7 of it: still struggling
        self.assertTrue(st["struggling"])
        self.assertIsNone(st["calm_since"])
        st = self.step(st, CALM, 180)                       # calm from here
        self.assertEqual((st["struggling"], st["calm_since"]), (True, 180))
        st = self.step(st, CALM, 180 + 9 * 60)
        self.assertTrue(st["struggling"])
        st = self.step(st, sig(load_per_core=1.6), 180 + 9 * 60 + 30)   # a spike resets the calm clock
        st = self.step(st, CALM, 2000)
        st = self.step(st, CALM, 2000 + 599)
        self.assertTrue(st["struggling"])
        st = self.step(st, CALM, 2000 + 600)
        self.assertEqual((st["struggling"], st["why"]), (False, []))

    def test_free_memory_needs_headroom_to_count_as_calm(self):
        st = self.step({}, sig(free_gb=3.0), 0)
        self.assertTrue(st["struggling"])
        st = self.step(st, sig(free_gb=4.0), 10)            # over 3.2 but under 3.2 / 0.7
        self.assertIsNone(st["calm_since"])
        st = self.step(st, sig(free_gb=5.0), 20)
        self.assertEqual(st["calm_since"], 20)


class Peers(unittest.TestCase):
    def test_peer_signals_new_old_and_junk(self):
        new = b.peer_signals({"ncpu": 4, "load1": 6, "psi_mem": 12.5, "mem_avail_b": 2 * GB, "mem_total_b": 16 * GB,
                              "agents": 7})
        self.assertEqual(new, {"mem_psi": 12.5, "load_per_core": 1.5, "free_gb": 2.0, "agents": 7, "ncpu": 4,
                               "mem_total": 16 * GB})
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
        self.assertEqual(b.choose("birchbox", False, peers, TH), ("birchbox", None))
        self.assertEqual(b.choose("birchbox", True, peers, TH)[0], "oakbox")
        self.assertEqual(b.choose("birchbox", True, peers[1:], TH), ("birchbox", None))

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


class Hook(unittest.TestCase):
    BUSY = {"here": "birchbox", "struggling": True, "why": ["memory pressure 20%"], "pick": "oakbox",
            "environmentId": "e-oak"}

    def ev(self, tool="mcp__t3-code__delegate_task", **inp):
        return {"session_id": "s1", "tool_name": tool, "tool_input": inp or {"task": "do it"}}

    def test_refuses_once_then_lets_the_same_call_run_here(self):
        seen = {}
        why = b.hook_decide(self.ev(), lambda: self.BUSY, seen, 1000)
        self.assertIn('target.environmentId "e-oak"', why)
        self.assertIn("birchbox is struggling right now (memory pressure 20%)", why)
        self.assertIsNone(b.hook_decide(self.ev(), lambda: self.BUSY, seen, 1010))           # repeated unchanged
        self.assertEqual(seen, {})
        self.assertIsNotNone(b.hook_decide(self.ev(), lambda: self.BUSY, seen, 1020))        # a new one is asked again
        self.assertIsNotNone(b.hook_decide(self.ev(), lambda: self.BUSY, seen, 1020 + b.RETRY_WINDOW + 1))  # stale

    def test_passes_without_asking_when_it_has_nothing_to_say(self):
        never = lambda: self.fail("pick_fn must not run")  # noqa: E731
        self.assertIsNone(b.hook_decide(self.ev(task="x", target={"environmentId": "e-elm"}), never, {}, 0))
        self.assertIsNone(b.hook_decide(self.ev("mcp__t3-code__t3_thread_launch", title="t", environmentId="e"),
                                        never, {}, 0))
        self.assertIsNone(b.hook_decide(self.ev("mcp__t3-code__t3_thread_list"), never, {}, 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: {**self.BUSY, "struggling": False}, {}, 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: {**self.BUSY, "pick": "birchbox"}, {}, 0))
        self.assertIsNone(b.hook_decide(self.ev(), lambda: None, {}, 0))

    def test_tools_and_their_fields(self):
        why = b.hook_decide(self.ev("mcp__t3-code__t3_thread_launch", title="t"), lambda: self.BUSY, {}, 0)
        self.assertIn('with environmentId "e-oak"', why)
        some = {"threads": [{"prompt": "a", "target": {"environmentId": "e"}}, {"prompt": "b"}]}
        why = b.hook_decide(self.ev("mcp__t3-code__create_threads", **some), lambda: self.BUSY, {}, 0)
        self.assertIn("target.environmentId of each thread", why)
        every = {"threads": [{"prompt": "a", "target": {"environmentId": "e"}}]}
        self.assertIsNone(b.hook_decide(self.ev("mcp__t3-code__create_threads", **every), lambda: self.BUSY, {}, 0))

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
            b.run_hook(sbtestenv_sb(), {}, "alice", home, io.StringIO(json.dumps(self.ev(task="other"))))
            b.run_hook(sbtestenv_sb(), {"BALANCE": "0"}, "alice", home, io.StringIO(json.dumps(self.ev(task="z"))))
        finally:
            sys.stdout = real
        d = json.loads(first)["hookSpecificOutput"]
        self.assertEqual((d["hookEventName"], d["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertEqual(out.getvalue(), first)       # the retry, bad input, an error and "off" print nothing
        self.assertEqual(second, "")

    def test_matcher_covers_the_three_tools_only(self):
        import re
        rx = re.compile(b.HOOK_MATCHER)
        for t in ("mcp__t3-code__delegate_task", "mcp__t3__t3_thread_launch", "mcp__t3-code__create_threads"):
            self.assertTrue(rx.fullmatch(t), t)
        self.assertFalse(rx.fullmatch("mcp__t3-code__t3_thread_list"))
        self.assertFalse(rx.fullmatch("Bash"))


def sbtestenv_sb():
    import sbcommon
    return sbcommon


class HookInstall(unittest.TestCase):
    def test_added_once_next_to_the_guard_and_in_skel(self):
        import importlib.machinery
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys.path.insert(0, os.path.join(root, "lib"))
        loader = importlib.machinery.SourceFileLoader("box_balance_t", os.path.join(root, "lib", "box"))
        spec = importlib.util.spec_from_loader("box_balance_t", loader)
        box = importlib.util.module_from_spec(spec)
        loader.exec_module(box)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        box.HOME = home
        box.sync_guard_hook()
        box.sync_balance_hook()
        box.sync_balance_hook()
        with open(os.path.join(home, ".claude", "settings.json")) as f:
            pre = json.load(f)["hooks"]["PreToolUse"]
        self.assertEqual([(g["matcher"], g["hooks"][0]["command"]) for g in pre],
                         [("Bash", box.GUARD_HOOK), (b.HOOK_MATCHER, box.BALANCE_HOOK)])
        with open(os.path.join(root, "share", "skel", ".claude", "settings.json")) as f:
            skel = json.load(f)["hooks"]["PreToolUse"]
        self.assertIn((b.HOOK_MATCHER, box.BALANCE_HOOK), [(g["matcher"], g["hooks"][0]["command"]) for g in skel])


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
