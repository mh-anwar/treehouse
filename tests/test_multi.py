"""Tests for lib/sbmulti.py (multi-box planning). Stdlib only, no network, no SSH:
    python3 -m unittest tests.test_multi -v"""

import io
import json
import os
import subprocess
import sys
import shutil
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbmulti as m  # noqa: E402


def row(name, score, ok=True):
    return {"name": name, "score": score, "ok": ok}


class Score(unittest.TestCase):
    def test_idle_box_scores_its_free_cores_times_speed(self):
        self.assertEqual(m.score({"ncpu": 4, "load1": 0.0, "level": "calm", "mem": 5}, 0.5), 2.0)

    def test_busy_full_or_out_of_memory_scores_low(self):
        self.assertEqual(m.score({"ncpu": 8, "load1": 9, "level": "calm"}), 0.0)
        self.assertEqual(m.score({"ncpu": 8, "load1": 0, "mem": 95}), 0.0)
        self.assertEqual(m.score({"ncpu": 8, "load1": 0, "disk_free": 2}), 0.0)
        self.assertAlmostEqual(m.score({"ncpu": 8, "load1": 0, "level": "busy"}), 2.4)
        self.assertEqual(m.score(None), 0.0)

    def test_sessions_that_wait_for_the_model_count_before_their_load_shows(self):
        d = {"ncpu": 8, "load1": 0.2, "load5": 0.1, "agents": 6}
        self.assertEqual(m.score(d), 5.0)                                   # 6 sessions at half a core
        self.assertEqual(m.score({**d, "agents": None}), 7.8)               # an older treehouse doesn't say
        self.assertEqual(m.score({**d, "load1": 5.0}), 3.0)                 # real load above that wins
        self.assertEqual(m.score({"ncpu": 8, "load1": 0, "load5": 4}), 6.0)  # between two test runs: not empty yet

    def test_a_person_keeps_cores_and_memory_caps_them(self):
        self.assertEqual(m.score({"ncpu": 8, "load1": 0, "person": True}), 6.0)
        self.assertEqual(m.score({"ncpu": 40, "load1": 0, "person": True}), 34.0)
        gb = 1 << 30
        d = {"ncpu": 24, "load1": 0, "mem_total_b": 30 * gb, "mem_avail_b": 9 * gb}
        self.assertEqual(m.score(d), 4.0)                                   # (9 - 3) GB at 1.5 GB a core
        self.assertEqual(m.score({**d, "mem_avail_b": 2 * gb}), 0.0)

    def test_starts_in_a_row_go_to_the_idle_big_machine_then_spread(self):
        gb = 1 << 30

        def idle(ncpu, **kw):
            return {"ncpu": ncpu, "load1": 0.3, "level": "calm", "agents": 1, "mem_total_b": 64 * gb,
                    "mem_avail_b": 60 * gb, **kw}
        boxes = {"smallbox": idle(8, person=True), "bigbox": idle(24), "midbox": idle(12)}
        sent, order = dict.fromkeys(boxes, 0), []
        for _ in range(24):
            to = m.pick([row(n, m.score(d, 1.0, sent[n] * m.PENDING_CORES)) for n, d in boxes.items()], "smallbox")
            sent[to] += 1
            order.append(to)
        self.assertEqual(order[:2], ["bigbox", "bigbox"])   # calm small machine, idle big one: both leave
        self.assertTrue(all(sent.values()), sent)           # and no machine takes them all
        self.assertGreater(sent["bigbox"], sent["midbox"])
        self.assertGreater(sent["midbox"], sent["smallbox"])

    def test_speeds_parse_and_ignore_junk(self):
        self.assertEqual(m.speeds({"BOX_SPEED": "oakbox=0.45, x=abc y=99 Big=2"}), {"oakbox": 0.45, "big": 2.0})


class PersonHere(unittest.TestCase):
    """Someone with T3 open counts; the T3s of linked machines, which hold connections all day, don't."""
    HEAD = "  sl  local_address rem_address   st\n"

    def here(self, remote, public="", state="01", port="0EBD"):
        class SB:
            boxes = staticmethod(lambda cfg: {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"})
            tailscale_ip4 = staticmethod(lambda: "100.64.0.1")
            public_mode = staticmethod(lambda cfg: public)
        with tempfile.TemporaryDirectory() as d:
            hexed = "".join(f"{int(x):02X}" for x in reversed(remote.split(".")))
            with open(os.path.join(d, "tcp"), "w") as f:
                f.write(self.HEAD + f"   0: 01004064:{port} {hexed}:C001 {state}\n")
            return m.person_here(SB, {"OWNER_T3_PORT": "3773", "OWNER_SITE_T3": "3775 /home/old"}, procnet=d, proc=d)

    def test_clients(self):
        self.assertTrue(self.here("100.64.0.9"))
        self.assertFalse(self.here("100.64.0.2"))                      # a linked machine's T3
        self.assertFalse(self.here("100.64.0.1"))
        self.assertTrue(self.here("100.64.0.1", public="cloudflare"))  # through this machine's own gate
        self.assertFalse(self.here("100.64.0.9", state="06"))
        self.assertFalse(self.here("100.64.0.9", port="1F90"))
        self.assertTrue(self.here("100.64.0.9", port="0EBF"))          # the T3 the site opens for the owner


class Pick(unittest.TestCase):
    def test_stays_here_unless_another_box_clearly_has_more_room(self):
        self.assertEqual(m.pick([row("a", 4), row("b", 5)], "a"), "a")
        self.assertEqual(m.pick([row("a", 1), row("b", 3)], "a"), "b")

    def test_never_picks_unreachable(self):
        self.assertEqual(m.pick([row("a", 0), row("b", 9, ok=False)], "a"), "a")

    def test_only_this_box(self):
        self.assertEqual(m.pick([row("a", 0)], "a"), "a")


class Shards(unittest.TestCase):
    def test_proportional_and_complete(self):
        plan = m.plan_shards(6, [row("a", 1), row("b", 2)], "a")
        self.assertEqual([i for i, _ in plan], list(range(6)))
        self.assertEqual(sum(1 for _, b in plan if b == "b"), 4)

    def test_everything_here_when_nobody_has_room(self):
        self.assertEqual(m.plan_shards(3, [row("a", 0), row("b", 0)], "a"), [(0, "a"), (1, "a"), (2, "a")])

    def test_unreachable_box_gets_nothing(self):
        self.assertTrue(all(b == "a" for _, b in m.plan_shards(4, [row("a", 1), row("b", 9, ok=False)], "a")))


class Identity(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_ssh_config_alias_wins_when_it_points_at_the_ip(self):
        self.assertEqual(m.ssh_dest("mt", "100.64.0.12", "ada", self.home, lambda n: "user x\nhostname 100.64.0.12\n"),
                         "mt")

    def test_falls_back_to_same_user_at_ip(self):
        self.assertEqual(m.ssh_dest("mt", "100.64.0.12", "ada", self.home, lambda n: "hostname mt\n"),
                         "ada@100.64.0.12")

    def test_boxes_json_override_and_rejects_option_injection(self):
        os.makedirs(os.path.join(self.home, ".sharedbox"))
        p = os.path.join(self.home, ".sharedbox", "boxes.json")
        with open(p, "w") as f:
            json.dump({"mt": "rowan@100.64.0.12"}, f)
        self.assertEqual(m.ssh_dest("mt", "100.64.0.12", "ada", self.home, lambda n: ""), "rowan@100.64.0.12")
        with open(p, "w") as f:
            json.dump({"mt": "-oProxyCommand=evil"}, f)
        self.assertEqual(m.ssh_dest("mt", "100.64.0.12", "ada", self.home, lambda n: ""), "ada@100.64.0.12")


def run_script(script, home, close_after=None):
    """Run a generated remote script with local sh, stdin held open like ssh does (closing it = interrupt)."""
    p = subprocess.Popen(["sh", "-c", script], env={"HOME": home, "PATH": "/usr/bin:/bin"},
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if close_after is not None:
        import time
        time.sleep(close_after)
        p.stdin.close()
    out = p.stdout.read()
    rc = p.wait(20)
    p.stdout.close()
    if not p.stdin.closed:
        p.stdin.close()
    return rc, out


class SyncAndScript(unittest.TestCase):
    def test_mirror_path_is_stable_and_safe(self):
        a = m.mirror_rel("host", "/home/u/projects/my app")
        self.assertEqual(a, m.mirror_rel("host", "/home/u/projects/my app"))
        self.assertNotEqual(a, m.mirror_rel("host", "/home/u/projects/other"))
        self.assertRegex(a, r"^\.sharedbox/mirror/my_app-[0-9a-f]{10}$")

    def test_rsync_git_uses_gitignore_filter_and_skips_dot_git(self):
        argv = m.rsync_argv("/p", True, "u@h", "rel")
        self.assertIn("--filter=:- .gitignore", argv)
        self.assertIn("--exclude=/.git", argv)
        self.assertEqual(argv[-2:], ["/p/", "u@h:rel/"])
        self.assertNotIn("--exclude=/.git", m.rsync_argv("/p", True, "u@h", "rel", with_git=True))
        self.assertIn("--exclude=node_modules", m.rsync_argv("/p", False, "u@h", "rel"))

    @unittest.skipUnless(shutil.which("rsync"), "needs rsync")
    def test_a_file_saved_twice_in_one_second_is_copied_again(self):
        """The same size and the same second: the other machine would check the older one."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(d + "/p")
        argv = m.rsync_argv(d + "/p", True, "u@h", "rel")
        i = argv.index("-e")
        argv = [*argv[:i], *argv[i + 2:-1], d + "/far/"]       # to a folder here, without ssh
        for text, ns in (("ver=1", 10**18 + 100), ("ver=2", 10**18 + 9 * 10**8)):
            with open(d + "/p/v.py", "w") as f:
                f.write(text)
            os.utime(d + "/p/v.py", ns=(ns, ns))
            subprocess.run(argv, check=True)
            with open(d + "/far/v.py") as f:
                self.assertEqual(f.read(), text)

    def test_prep_key_changes_with_lockfile(self):
        d = tempfile.mkdtemp()
        k0 = m.prep_key(d, "npm ci")
        with open(os.path.join(d, "package-lock.json"), "w") as f:
            f.write("{}")
        k1 = m.prep_key(d, "npm ci")
        self.assertNotEqual(k0, k1)
        self.assertEqual(k1, m.prep_key(d, "npm ci"))
        self.assertNotEqual(k1, m.prep_key(d, "pnpm i"))

    def test_remote_script_runs_and_returns_exit_code(self):
        """Run the generated script with a local sh, a fake HOME as the 'remote' home."""
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "rel", "sub"))
        s = m.remote_script("rel", "sub", ["sh", "-c", 'echo "$BOX_SHARD:$(basename $PWD)"; exit 3'],
                            {"BOX_SHARD": 2}, prep="touch prepped", key="k1")
        rc, out = run_script(s, home)
        self.assertEqual(rc, 3)
        self.assertIn(b"2:sub", out)
        self.assertTrue(os.path.exists(os.path.join(home, "rel", "sub", "prepped")))
        with open(os.path.join(home, "rel.prep")) as f:
            self.assertEqual(f.read().strip(), "k1")
        self.assertTrue(os.path.exists(os.path.join(home, "rel.used")))  # the weekly clean's "last used" stamp
        os.remove(os.path.join(home, "rel", "sub", "prepped"))
        run_script(s, home)
        self.assertFalse(os.path.exists(os.path.join(home, "rel", "sub", "prepped")), "prep re-ran with same key")

    def test_remote_script_missing_folder(self):
        self.assertEqual(run_script(m.remote_script("nope", ".", ["true"]), tempfile.mkdtemp())[0], 97)

    def test_closing_stdin_kills_the_remote_job(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "rel"))
        import time
        t = time.time()
        rc, _ = run_script(m.remote_script("rel", ".", ["sleep", "30"]), home, close_after=0.5)
        self.assertNotEqual(rc, 0)
        self.assertLess(time.time() - t, 10)



class PeerAnswers(unittest.TestCase):
    def test_a_malformed_peer_is_odd_never_a_crash(self):
        import sbmulti
        self.assertIsNone(sbmulti.clean_box({"v": 1, "ncpu": "8", "load1": 1}))
        self.assertIsNone(sbmulti.clean_box({"v": 1, "ncpu": 8, "checks": {"slots": "x"}}))
        d = sbmulti.clean_box({"v": 1, "ncpu": 8, "load1": 1.5, "level": "\x1b[2Jbusy", "why": "a\x1b]0;x\x07"})
        self.assertEqual(d["level"], "")
        self.assertNotIn("\x1b", d["why"])
        self.assertGreater(sbmulti.score(d), 0)


class Maintenance(unittest.TestCase):
    """A machine marked for planned work gets no checks, builds, sessions or test browsers: they all go by its score."""

    def setUp(self):
        import sbcommon as sb
        self.sb, self.folder = sb, os.path.join(tempfile.mkdtemp(), "recovery")
        os.makedirs(self.folder)
        p = mock.patch.object(sb, "STATE_DIR", os.path.dirname(self.folder))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, os.path.dirname(self.folder))

    def write(self, name, data):
        with open(os.path.join(self.folder, name), "w") as f:
            json.dump(data, f)

    def answer(self, **kw):
        body = io.BytesIO(json.dumps({"v": 1, "name": "oakbox", "ncpu": 16, "load1": 0, **kw}).encode())
        with mock.patch.object(m._OPENER, "open", lambda *a, **k: body):
            return m.fetch_box("100.64.0.2", 1)[0]

    def test_a_marked_machine_has_no_room(self):
        self.assertEqual(m.score(self.answer()), 16.0)
        self.assertEqual(m.score(self.answer(maintenance=True)), 0.0)            # it says so itself
        self.write("maintenance-view.json", {"oakbox": time.time() + 60})
        self.assertEqual(m.score(self.answer()), 0.0)                            # it can't: marked from another machine
        self.write("maintenance-view.json", {"oakbox": time.time() - 60})
        self.assertEqual(m.score(self.answer()), 16.0)                           # over

    def test_its_own_mark_counts_at_once_and_ends_at_once(self):
        now = int(time.time())
        self.write("maintenance.json", {"at": now - 5, "until": now + 3600})
        self.assertTrue(m.local_summary(self.sb, "birchbox")["maintenance"])
        self.write("maintenance.json", {"at": now - 5, "until": now + 3600, "cleared": now})
        self.assertFalse(m.local_summary(self.sb, "birchbox")["maintenance"])

if __name__ == "__main__":
    unittest.main()
