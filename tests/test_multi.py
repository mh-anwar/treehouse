"""Tests for lib/sbmulti.py (multi-box planning). Stdlib only, no network, no SSH:
    python3 -m unittest tests.test_multi -v"""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
import select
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


class Routing(unittest.TestCase):
    def test_route_changes_and_equal_cost_paths_disclose_no_interface_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "lan/device").mkdir(parents=True)
            (p / "lan/type").write_text("1")
            (p / "lan/speed").write_text("1000")
            (p / "radio/phy80211").mkdir(parents=True)
            (p / "wireless").write_text("radio: 0000  24.  -81.  -256.\n")

            def sample(metric):
                (p / "route").write_text("Iface Destination\ninvalid row\n"
                    "radio 00000000 0 0000 0 0 1 00000000\nradio 00000000 0 0003 0 0 1 00000080\n"
                    f"lan 00000000 0 0003 0 0 100 00000000\nradio 00000000 0 0003 0 0 {metric} 00000000\n")
                return m.local_link(p / "route", p, p / "wireless", 1000)

            self.assertEqual(sample(600), {"kind": "wired", "mbps": 1000, "at": 1000})
            for metric in (50, 100):
                self.assertIn("weak", m.link_reason({"link": sample(metric)}, now=1000))
            (p / "lan/carrier").write_text("0")
            self.assertEqual(sample(600), {"kind": "wifi", "dbm": -81, "at": 1000})
            (p / "wireless").unlink()
            self.assertEqual(sample(600), {"kind": "wifi", "at": 1000})
            (p / "route").unlink()
            self.assertEqual(m.local_link(p / "route", p, now=1000), {"kind": "unknown", "at": 1000})

    def test_first_install_join_and_mixed_version_upgrade(self):
        sb = mock.Mock()
        sb.tailscale_ip4.return_value = "100.64.0.1"
        sb.boxes.return_value = {"here": "100.64.0.1"}
        local = {"ncpu": 4}
        peers = {"100.64.0.2": {"v": 1, "ncpu": 48, "wifi": True}, "100.64.0.3": {"v": 1, "ncpu": 12}}
        def survey():
            with mock.patch.object(m, "local_summary", return_value=local), mock.patch.object(m, "ssh_dest", return_value="dest"), \
                    mock.patch.object(m, "fetch_box", side_effect=lambda ip, port: (m.clean_box(peers[ip]), "")):
                rows, me = m.survey(sb, {}, "ada", "/home/ada", check_ssh=False, pending={"oakbox": 1})
            return m.pick(rows, me), rows
        self.assertEqual(survey()[0], "here")
        sb.boxes.return_value.update(oakbox="100.64.0.2", elmbox="100.64.0.3")
        best, rows = survey()
        self.assertEqual(best, "elmbox")
        self.assertTrue(rows[-1]["ok"])   # explicit --on still works
        self.assertIn("Wi-Fi", rows[-1]["why"])
        self.assertNotIn("oakbox", dict(m.plan_shards(10, rows, "here")).values())
        peers["100.64.0.2"].update(wifi=False, link={"kind": "wired", "at": time.time(), "mbps": 1000})
        self.assertEqual(survey()[0], "oakbox")
        local.update(wifi=True)
        self.assertEqual(survey()[0], "here")

    def test_unknown_link_keeps_the_wifi_flag_at_either_end(self):
        peer = m.clean_box({"v": 1, "ncpu": 8, "wifi": True, "link": {"kind": "unknown", "at": 1000}})
        self.assertEqual(m.score(peer, now=1000), 4)
        for source, dest in ((peer, {}), ({}, peer)):
            self.assertFalse(m.transfer_reason(source, dest, bulk=False, now=1000))
            self.assertIn("Wi-Fi", m.transfer_reason(source, dest, now=1000))
        # A positive flag can't make an expired or incomplete reading usable.
        for link in ({"kind": "unknown", "at": 909}, {"kind": "unknown"}):
            self.assertEqual(m.score({**peer, "link": link}, now=1000), 0)

    def test_slow_answer_is_measured_here_and_cannot_be_forged(self):
        body = io.BytesIO(json.dumps({"v": 1, "ncpu": 48, "reply_ms": 0}).encode())
        with mock.patch.object(m._OPENER, "open", return_value=body), mock.patch.object(m.time, "monotonic", side_effect=[1, 1.4]), \
                mock.patch.object(m, "in_maintenance", return_value=False):
            data, why = m.fetch_box("100.64.0.2", 1)
        self.assertEqual((why, data["reply_ms"], m.score(data)), ("", 400, 0))
        self.assertEqual(m.score(dict(data, reply_ms=100)), 24)

    def test_stale_malformed_and_low_disk(self):
        for sample in ({"kind": "wifi", "at": 909}, {"kind": "wired", "at": 1031}, {"kind": "wired", "at": True},
                       {"kind": "wired", "at": 1000, "mbps": 10}, {"kind": "wifi", "at": 1000, "dbm": -75}, [], None):
            d = m.clean_box({"v": 1, "ncpu": 8, "link": sample})
            self.assertEqual(m.score(d, now=1000), 0)
            self.assertEqual(m.score(d, local=True, now=1000), 8)
            self.assertTrue(m.transfer_reason(d, {}, now=1000))
        for pressure in ({"disk_free": 14.9}, {"disk_free_b": 3 << 30}, {"disk_total_b": 100 << 30, "disk_free_b": 10 << 30}):
            self.assertEqual(m.score({"ncpu": 24, **pressure}), 0)
        self.assertEqual(m.score({"ncpu": 24, "psi_io": 50}), 12)
        stalled = m.clean_box({"v": 1, "ncpu": 24, "psi_io_full": 25})
        self.assertEqual(m.score(stalled), 0)
        self.assertTrue(m.transfer_reason(stalled, {}))
        self.assertFalse(m.transfer_reason(stalled, {}, bulk=False))
        self.assertIsNone(m.clean_box({"v": 1, "psi_io_full": 101}))
        for value in (True, -1, float("inf"), float("nan"), "20"):
            self.assertIsNone(m.clean_box({"v": 1, "disk_free_b": value}))

    def test_shards_and_ties_do_not_depend_on_response_order(self):
        rows = [row("oakbox", 8), row("elmbox", 8), row("here", 1)]
        for order in (rows, rows[::-1], rows[1:] + rows[:1]):
            self.assertEqual(m.pick(order, "here"), "elmbox")
            self.assertEqual(m.plan_shards(3, order, "here"), [(0, "elmbox"), (1, "elmbox"), (2, "oakbox")])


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


def run_script(script, home, *, disconnect=None):
    """Keep the local equivalent of the SSH pipe open until the requested phase."""
    with subprocess.Popen(["sh", "-c", script], env={"HOME": home, "PATH": "/usr/bin:/bin"},
                          stdin=subprocess.DEVNULL if disconnect == "early" else subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        if disconnect == "ready":
            if not select.select([p.stdout], [], [], 10)[0] or p.stdout.readline() != b"ready\n":
                raise AssertionError("remote command never started")
            p.stdin.close()
        try:
            rc = p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        if disconnect:
            closed = select.poll()
            closed.register(p.stdout, select.POLLHUP)
            if not closed.poll(2000):
                raise AssertionError("a remote child still holds the output pipe")
        return rc, p.stdout.read()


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
        d = self.enterContext(tempfile.TemporaryDirectory())
        k0 = m.prep_key(d, "npm ci")
        with open(os.path.join(d, "package-lock.json"), "w") as f:
            f.write("{}")
        k1 = m.prep_key(d, "npm ci")
        self.assertNotEqual(k0, k1)
        self.assertEqual(k1, m.prep_key(d, "npm ci"))
        self.assertNotEqual(k1, m.prep_key(d, "pnpm i"))

    def test_remote_script_runs_and_returns_exit_code(self):
        """Run the generated script with a local sh, a fake HOME as the 'remote' home."""
        home = self.enterContext(tempfile.TemporaryDirectory())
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
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(run_script(m.remote_script("nope", ".", ["true"]), home)[0], 97)

    def test_closing_stdin_kills_the_remote_job(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home, "rel")
            root.mkdir()
            # A link already lost during shell startup must not start setup or work.
            script = m.remote_script("rel", ".", ["touch", "ran"], prep="touch prepared", key="key")
            self.assertEqual(run_script(script, home, disconnect="early")[0], 130)
            self.assertEqual(list(root.iterdir()), [])
            # Synchronize on actual command output instead of a launch-time guess.
            wait = "echo ready; exec sleep 15"
            for prep in (False, True):
                script = m.remote_script("rel", ".", ["sh", "-c", wait], prep=wait if prep else "", key="key")
                self.assertEqual(run_script(script, home, disconnect="ready")[0], 130)
                self.assertFalse(Path(home, "rel.prep").exists())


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
