"""Agent balancing (lib/sbbalance.py): thresholds, hysteresis, the pick, the T3 hook, and the hook's install; the
weekly clean's `box run` mirror pruning (lib/sbweekly.py). Stdlib only, no /proc, network or T3:
    python3 -m unittest tests.test_balance -v"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)
import sbboxrules  # noqa: E402
import sbhooks  # noqa: E402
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

    def test_disk_stall_keeps_warm_session_off_the_hub_while_it_recovers(self):
        import sbplace
        sb = mock.Mock()
        sb.agent_sessions.return_value = 2
        state = {}
        # A single busy background reader is common on a healthy machine.
        # Only full stalls enter cooldown. A brief dip below 25% must not
        # immediately reclaim a session from a healthy, eligible peer.
        for t, waits, expected in ((0, 0, "hub"), (10, 25, "peer"), (20, 20, "peer"),
                                   (30, 16, "peer"), (629, 0, "peer"), (630, 0, "hub")):
            sb.box_load.return_value = dict(ncpu=8, loadavg=[1, 1, 1], psi_mem=0, psi_io=90, psi_io_full=waits,
                                            mem_total=32 * GB, mem_avail=16 * GB)
            state = self.step(state, b.local_signals(sb), t)
            with self.subTest(t=t):
                self.assertEqual(sbplace.choose("hub", {"hub": 4, "peer": 3}, {"peer"}, state["struggling"],
                                                warm=True, cores=1), expected)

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
                              "agents": 7, "psi_io_full": 25})
        self.assertEqual(new, {"psi_io_full": 25, "mem_psi": 12.5, "load_per_core": 1.5, "free_gb": 2.0, "agents": 7, "ncpu": 4,
                               "mem_total": 16 * GB})
        self.assertIn("disk", b.peer_reasons({}, new)[0])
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

    def test_what_a_machine_says_about_its_t3_beats_the_address(self):
        """An old address that only forwards to a T3 on another machine must not look like a T3 there."""
        envs = [{"environmentId": "moved", "label": "hub", "urls": ["http://elmbox.tn.ts.net:3773"]},
                {"environmentId": "own", "label": "x", "urls": ["http://elmbox.tn.ts.net:3783"]},
                {"environmentId": "site", "label": "oakbox", "urls": []}]
        names = {"oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}
        self.assertEqual(b.env_map(envs, names, {"moved": ("oakbox", True), "own": ("elmbox", True), "site": ("oakbox", False)}),
                         {"oakbox": "moved", "elmbox": "own"})
        self.assertEqual(b.env_map(envs[:1], names, {"other": ("elmbox", True)}), {})

    def test_peers_are_judged_by_their_own_size(self):
        small = {"mem_psi": 0, "load_per_core": 0.1, "free_gb": 2.5, "agents": 7, "ncpu": 4, "mem_total": 16 * GB}
        big = {"mem_psi": 0, "load_per_core": 0.1, "free_gb": 2.5, "agents": 7, "ncpu": 32, "mem_total": 128 * GB}
        self.assertEqual(b.peer_reasons({}, small), [])                       # 2.5 GB free of 16 is fine for it
        self.assertEqual(b.peer_reasons({}, big), ["2.5 GB of memory free"])  # of 128 it isn't (needs 12.8)
        self.assertEqual(b.peer_reasons({}, {**small, "agents": 12}), ["12 agents running"])   # 3 per core of 4
        self.assertEqual(b.peer_reasons({}, {**big, "free_gb": 50, "agents": 12}), [])

    def test_pick_excludes_workers_without_disk_room_or_in_maintenance(self):
        import sbplace
        w = mock.Mock(boxes={"birchbox": "", "oakbox": "", "elmbox": ""})
        w.here.return_value = "birchbox"
        w.speeds.return_value = {}
        w.envs.return_value = {"oakbox": "e1", "elmbox": "e2"}
        w.numbers.return_value = [{"name": "birchbox", "data": {"ncpu": 4}},
                                  {"name": "oakbox", "data": {"ncpu": 32, "disk_free": 9}},
                                  {"name": "elmbox", "data": {"ncpu": 32, "maintenance": True}}]
        with mock.patch.object(b, "sample", return_value=({"struggling": False, "why": []}, CALM, TH)), \
                mock.patch.object(sbplace, "World", return_value=w), mock.patch.object(sbplace, "sent", return_value=[]):
            got = b.pick(None, {}, "ada", "/home/ada")
        self.assertEqual(got["pick"], "birchbox")
        self.assertIn("disk space", got["peers"][0]["why"])
        self.assertIn("maintenance", got["peers"][1]["why"])

    def test_pick_text(self):
        p = {"here": "birchbox", "struggling": True, "why": ["load 2.5 per core"], "pick": "oakbox", "room": 0.0,
             "environmentId": "e-oak", "signals": {**CALM, "load_per_core": 2.5},
             "peers": [{"name": "oakbox", "score": 3.0, "env": "e-oak", "why": "", "struggling": []},
                       {"name": "elmbox", "score": 1.0, "env": "", "why": "", "struggling": []}]}
        t = b.pick_text(p)
        self.assertIn("birchbox: is struggling: load 2.5 per core", t)
        self.assertIn("on oakbox: T3 environmentId e-oak", t)
        self.assertIn("elmbox: no T3 link from here", t)
        self.assertIn("delegates here", b.pick_text({**p, "struggling": False, "pick": "birchbox"}))

    def test_iso_time(self):
        self.assertEqual(b.iso_time("2026-01-02T03:04:05.151Z"), 1767323045)
        self.assertEqual(b.iso_time(None), 0)


class Hook(unittest.TestCase):
    def test_matcher_covers_every_tool_that_starts_a_session(self):
        import re

        import sbplace
        for t in sbplace.TOOLS:
            self.assertTrue(re.fullmatch(b.HOOK_MATCHER, "mcp__t3-code__" + t))
        self.assertFalse(re.fullmatch(b.HOOK_MATCHER, "mcp__t3-code__t3_thread_list"))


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
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        self.path = os.path.join(self.home, ".claude", "settings.json")
        home = mock.patch.object(sbboxrules, "HOME", self.home)
        home.start()
        self.addCleanup(home.stop)

    def add_both(self):
        sbboxrules.sync_guard_hook()
        sbboxrules.sync_balance_hook()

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
                         [("Edit", "my-lint"), ("Bash", sbhooks.GUARD_HOOK), (b.HOOK_MATCHER, sbhooks.BALANCE_HOOK)])
        self.assertEqual(sbhooks.remove_ours(self.home), 2)
        with open(self.path) as f:
            cfg = json.load(f)
        self.assertEqual((cfg["theme"], cfg["hooks"]["PreToolUse"], cfg["hooks"]["Stop"]), ("dark", [mine], [{"hooks": []}]))
        self.assertEqual(sbhooks.remove_ours(self.home), 0)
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
        self.assertEqual(sbhooks.remove_ours(self.home), 0)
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
        sbhooks.remove_ours(self.home)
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
            cmd = sbhooks.BALANCE_HOOK.replace(sbhooks.BALANCE_HOOK_OLD.split()[0], fake)
            r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (0, out, ""))

    def test_the_old_failing_closed_spelling_is_upgraded_in_place(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"hooks": {"PreToolUse": [{"matcher": b.HOOK_MATCHER, "hooks": [
                {"type": "command", "command": sbhooks.BALANCE_HOOK_OLD}]}]}}, f)
        os.makedirs(os.path.join(self.home, ".sharedbox"))
        open(os.path.join(self.home, ".sharedbox", "balance-hook-added"), "w").close()   # added long ago
        sbboxrules.sync_balance_hook()
        sbboxrules.sync_balance_hook()
        self.assertEqual(self.pre(), [{"matcher": b.HOOK_MATCHER, "hooks": [
            {"type": "command", "command": sbhooks.BALANCE_HOOK}]}])
        self.assertEqual(sbhooks.remove_ours(self.home), 1)                             # removing still finds it

    def test_a_tool_added_later_reaches_an_installed_hook(self):
        old = {"matcher": b.HOOK_MATCHER_OLD, "hooks": [{"type": "command", "command": sbhooks.BALANCE_HOOK}]}
        mine = {"matcher": "mcp__mine", "hooks": [{"type": "command", "command": sbhooks.BALANCE_HOOK}]}
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"hooks": {"PreToolUse": [old, mine]}}, f)
        sbboxrules.sync_balance_hook()
        sbboxrules.sync_balance_hook()
        self.assertEqual(self.pre(), [dict(old, matcher=b.HOOK_MATCHER), mine])

    def test_existing_accounts_get_gradles_idle_time_once(self):
        folder, line = os.path.join(self.home, ".gradle"), "org.gradle.daemon.idletimeout=900000\n"
        path = os.path.join(folder, "gradle.properties")
        sbboxrules.sync_gradle_idle()
        self.assertFalse(os.path.exists(folder))        # Gradle was never used: asked again next time
        for cur, added in (("org.gradle.jvmargs=-Xmx8g", True), ("org.gradle.daemon.idletimeout = 60000\n", False),
                           ("# org.gradle.daemon.idletimeout=1\n", True), (None, True)):
            shutil.rmtree(self.home)
            os.makedirs(folder)
            if cur is not None:
                with open(path, "w") as f:
                    f.write(cur)
            sbboxrules.sync_gradle_idle()
            with open(path) as f:
                got = f.read()
            self.assertTrue(got.startswith(cur or ""))
            self.assertEqual("\n" + line in got, added, cur)
        os.remove(path)
        sbboxrules.sync_gradle_idle()
        self.assertFalse(os.path.exists(path))          # taken out by somebody: stays out

    def test_fresh_settings_use_the_same_absolute_commands(self):
        root = sbtestenv.ROOT
        with open(os.path.join(root, "share", "skel", ".claude", "settings.json")) as f:
            skel = json.load(f)["hooks"]["PreToolUse"]
        got = [(g["matcher"], g["hooks"][0]["command"]) for g in skel]
        self.assertIn((b.HOOK_MATCHER, sbhooks.BALANCE_HOOK), got)
        self.assertIn(("Bash", sbhooks.GUARD_HOOK), got)
        self.assertTrue(sbhooks.BALANCE_HOOK.startswith("/"))
        import tomllib
        with open(os.path.join(root, "etc", "codex-requirements.toml"), "rb") as f:
            codex = tomllib.load(f)
        self.assertEqual(set(codex), {"hooks"})                 # it adds our hook and restricts nothing
        (g,) = codex["hooks"]["PreToolUse"]
        self.assertEqual((g["matcher"], g["hooks"][0]["command"]), (b.HOOK_MATCHER, sbhooks.BALANCE_HOOK))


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


class Unfit(unittest.TestCase):
    def test_why_a_machine_takes_nothing_says_nothing_about_who_uses_it(self):
        ok = {"ncpu": 8, "load1": 1, "load5": 1, "mem_total_b": 64 << 30, "mem_avail_b": 50 << 30, "agents": 1, "disk_free": 50}
        self.assertEqual(b.unfit({}, ok, 15), "")
        self.assertIn("maintenance", b.unfit({}, {**ok, "maintenance": True}, 15))
        self.assertIn("disk space", b.unfit({}, {**ok, "disk_free": 5}, 15))
        self.assertEqual(b.unfit({}, {**ok, "agents": 99}, 15), "it is busy past its limits")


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

    def test_a_low_disk_shortens_the_wait_but_0_still_means_never(self):
        for setting, want in (("7", sbweekly.MIRROR_LOW_DAYS), ("1", 1.0), ("0", 0.0)):
            self.assertEqual(sbweekly.plan_from({"MIRROR_KEEP_DAYS": setting}, False, low=True)["mirror_keep_days"], want)

    def test_only_the_copies_when_asked(self):
        old, recent = self.mirror("app-0123456789", 4, stamp_days=4), self.mirror("api-bbbbbbbbbb", 4, stamp_days=1)
        cache = os.path.join(self.home, ".npm", "_cacache", "x")
        touch(cache, 4)
        plan = {**sbweekly.plan_from({}, False, low=True), "only_mirrors": True}
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            rep = sbweekly.run_user(plan)
        self.assertEqual({r["reason"] for r in rep["deleted"]}, {sbweekly.MIRROR_REASON})
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(recent) and os.path.exists(cache))


if __name__ == "__main__":
    unittest.main()
