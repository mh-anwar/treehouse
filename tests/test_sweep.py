"""The smart janitor (lib/sbsweep.py, `sharedbox-janitor sweep`): every rule on made-up machines, the "never touch"
cases first, a last-minute check that activity cancels a pending stop, and the switch: report mode
never acts. A fake /proc stands in for the machine; no root, no processes are signalled.
    python3 -m unittest tests.test_sweep -v"""

import contextlib
import importlib.machinery
import io
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbcheckq  # noqa: E402
import sbsweep as s  # noqa: E402

UID, OTHER = 2000, 2001
SLICE = f"/user.slice/user-{UID}.slice"
APP = f"{SLICE}/user@{UID}.service/app.slice"
AGENTS = f"{APP}/app-t3code.slice/app-t3code-agents.slice/app-t3code-agents-6fee0fa8.slice"
MANAGER = 900
T3 = 1000          # T3's process launcher (sb-t3.service)
HZ = s.HZ
CFG = s.settings({})


class FakeProc:
    """A /proc with just what the census reads: cgroup, stat, status, cmdline, fd links, net/tcp."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="sbsweep-proc-")
        self.tcp = []
        self.add(MANAGER, 1, "systemd", f"{SLICE}/user@{UID}.service/init.scope", argv=["/lib/systemd/systemd", "--user"])
        self.add(T3, MANAGER, "t3", f"{APP}/sb-t3.service", argv=["/home/alice/.t3/t3", "__process-launcher"])

    def add(self, pid, ppid, comm, cg, argv=None, state="S", tty=0, cpu=0, start=100, rss=1000, puid=UID,
            socks=(), netns="net:[1]", nspid=None):
        d = os.path.join(self.root, str(pid))
        os.makedirs(os.path.join(d, "fd"), exist_ok=True)
        os.makedirs(os.path.join(d, "ns"), exist_ok=True)
        with open(os.path.join(d, "cgroup"), "w") as f:
            f.write(f"0::{cg}\n")
        fields = [state, ppid, pid, pid, tty] + [0] * 6 + [cpu, 0] + [0] * 6 + [start, 0, rss]
        with open(os.path.join(d, "stat"), "w") as f:
            f.write(f"{pid} ({comm}) " + " ".join(map(str, fields)) + " 0 0\n")
        with open(os.path.join(d, "status"), "w") as f:
            f.write(f"Name:\t{comm}\nUid:\t{puid}\t{puid}\t{puid}\t{puid}\nNSpid:\t{pid}"
                    + (f"\t{nspid}" if nspid else "") + "\n")
        with open(os.path.join(d, "cmdline"), "wb") as f:
            f.write(b"\0".join(x.encode() for x in (argv or [comm])) + b"\0")
        for i, ino in enumerate(socks):
            os.symlink(f"socket:[{ino}]", os.path.join(d, "fd", str(i + 3)))
        os.symlink(netns, os.path.join(d, "ns", "net"))
        return pid

    def listen(self, ino, port):
        self.tcp.append((ino, "0A", port))

    def conn(self, ino, port):
        self.tcp.append((ino, "01", port))

    def write_net(self):
        os.makedirs(os.path.join(self.root, "net"), exist_ok=True)
        lines = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
        for n, (ino, st, port) in enumerate(self.tcp):
            lines.append(f"   {n}: 0100007F:{port:04X} 0100007F:D431 {st} 00000000:00000000 00:00000000 00000000  "
                         f"{UID}        0 {ino} 1 0000000000000000 100 0 0 10 0")
        with open(os.path.join(self.root, "net", "tcp6"), "w") as f:
            f.write(lines[0] + "\n")
        with open(os.path.join(self.root, "net", "tcp"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def procs(self):
        self.write_net()
        return s.read_procs({UID, OTHER}, self.root)

    def run(self, state=None, now=10_000.0, t3=None, keep=frozenset(), cfg=CFG, containers=(), alive=None, boot=0):
        procs = self.procs()
        return s.account_pass(UID, "/nonexistent", procs, state or {}, now, cfg,
                              t3 if t3 is not None else {"running": True, "since": 0.0, "known": set()},
                              keep, s.tcp_snapshot(self.root), "net:[1]", self.root, containers=containers,
                              alive=alive, classify=sbcheckq.classify, boot=boot)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def scope(name="t3code-claude-0511d4b5.scope"):
    return f"{AGENTS}/{name}"


class Base(unittest.TestCase):
    def setUp(self):
        self.p = FakeProc()
        self.addCleanup(self.p.cleanup)

    def assert_due_after(self, state, start, wait):
        """Advance at valid sample intervals, checking both sides of the exact deadline."""
        for offset in range(600, wait, 600):
            items, state = self.p.run(state, start + offset)
            self.assertFalse(s.ready(items[0], start + offset))
        due = start + wait
        items, state = self.p.run(state, due - 1)
        self.assertFalse(s.ready(items[0], due - 1))
        items, _ = self.p.run(state, due)
        self.assertTrue(s.ready(items[0], due))
        return items[0]


class NeverTouch(Base):
    def test_live_agent_session_and_everything_it_started(self):
        self.p.add(10, T3, "claude", scope(), argv=["/home/alice/.local/bin/claude"])
        self.p.add(11, 10, "MainThread", scope(), argv=["node", "vite"])
        self.p.add(12, MANAGER, "ssh", scope(), argv=["ssh: /home/alice/.ssh/cm-1 [mux]"])  # adopted, same scope
        items, _ = self.p.run()
        self.assertEqual(items, [])

    def test_unknown_agent_started_by_t3(self):
        # a provider treehouse doesn't know by name: its parent is T3 (outside the scope, not systemd): alive
        self.p.add(10, T3, "newagent", scope("t3code-muse-1a2b3c4d.scope"))
        self.p.add(11, 10, "sleep", scope("t3code-muse-1a2b3c4d.scope"))
        self.assertEqual(self.p.run()[0], [])

    def test_agent_t3_lists_as_its_own(self):
        self.p.add(10, MANAGER, "newagent", scope("t3code-muse-1a2b3c4d.scope"), start=555)
        items, _ = self.p.run(t3={"running": True, "since": 0, "known": {(10, 555)}})
        self.assertEqual(items, [])

    def test_only_agent_session_scopes_are_judged(self):
        for n, unit in enumerate(("sb-myapp.service", "session-4.scope", "tmux-spawn-1.scope", "run-p1-i2.scope",
                                  "t3code-terminal-1a2b3c4d.scope", "t3code-preview-1a2b3c4d.scope",
                                  "docker.service")):
            self.p.add(100 + n, MANAGER, "sleep", f"{APP}/{unit}")
        self.assertEqual(self.p.run()[0], [])

    def test_without_the_accounts_manager_nothing_looks_dead(self):
        shutil.rmtree(os.path.join(self.p.root, str(MANAGER)))
        self.p.add(20, MANAGER, "sleep", scope())
        self.assertEqual(self.p.run()[0], [])

    def test_other_accounts_are_not_read(self):
        self.p.add(20, 1, "sleep", f"/user.slice/user-{OTHER}.slice/user@{OTHER}.service/app.slice/"
                                   "t3code-claude-0511d4b5.scope", puid=OTHER)
        items, _ = self.p.run()
        self.assertEqual(items, [])
        self.assertNotIn(20, s.read_procs({UID}, self.p.root))

    def test_system_processes_are_never_read(self):
        self.p.add(30, 1, "sleep", "/system.slice/t3code-claude-0511d4b5.scope", puid=0)
        self.assertNotIn(30, self.p.procs())

    def test_maybe_used_by_a_person_is_only_shown(self):
        cases = [("sleep", {"tty": 34816}), ("tmux: server", {}), ("nvim", {}), ("postgres", {}),
                 ("sleep", {"netns": "net:[99]"})]
        units = [f"t3code-claude-{i:08x}.scope" for i in range(len(cases))]
        for pid, (unit, (comm, kw)) in enumerate(zip(units, cases), 20):
            self.p.add(pid, MANAGER, comm, scope(unit), **kw)
        items, _ = self.p.run()
        self.assertCountEqual([(i["unit"], i["verdict"]) for i in items], [(unit, "flag") for unit in units])
        self.assertFalse(any(s.ready(i, 99e9) for i in items))

    def test_keep_list(self):
        self.p.add(20, MANAGER, "sleep", scope())
        self.assertEqual(self.p.run(keep={"t3code-claude-0511d4b5.scope"})[0], [])
        self.assertEqual(self.p.run(keep={"sleep"})[0], [])

    def test_busy_leftover_is_only_shown(self):
        self.p.add(20, MANAGER, "python3", scope(), cpu=0)
        items, state = self.p.run({}, 10_000.0)
        shutil.rmtree(os.path.join(self.p.root, "20"))
        self.p.add(20, MANAGER, "python3", scope(), cpu=HZ * 60)   # a whole core for the last minute
        items, state = self.p.run(state, 10_060.0)
        self.assertEqual([i["verdict"] for i in items], ["flag"])
        self.assertIn("CPU", items[0]["why"])

    def test_unknown_provider_while_t3_is_down_is_only_shown(self):
        self.p.add(20, MANAGER, "sleep", scope("t3code-acp-1a2b3c4d.scope"))
        items, _ = self.p.run(t3={"running": False, "since": 0, "known": set()})
        self.assertEqual([i["verdict"] for i in items], ["flag"])


class Leftovers(Base):
    def test_dead_session_waits_its_time_then_is_ready(self):
        self.p.add(20, MANAGER, "ssh", scope(), argv=["ssh: /home/alice/.ssh/cm-1 [mux]"])
        items, state = self.p.run({}, 10_000.0)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("leftover", "auto")])
        self.assertFalse(s.ready(items[0], 10_000.0))               # never on the pass that first finds it
        wait = int(CFG["leftover_min"] * 60)
        item = self.assert_due_after(state, 10_000, wait)
        pub = s.public_item(item, 10_000 + wait)
        self.assertEqual(pub["unit"], "t3code-claude-0511d4b5.scope")
        self.assertNotIn("key", pub)

    def test_server_waits_for_nobody_connecting(self):
        self.p.add(20, MANAGER, "MainThread", scope(), argv=["node", "vite"], socks=[777, 778])
        self.p.listen(777, 5173)
        self.p.conn(778, 5173)
        items, state = self.p.run({}, 10_000.0)
        self.assertEqual(items[0]["rule"], "leftover-server")
        self.assertEqual(items[0]["ports"], [5173])
        self.p.tcp = [(777, "0A", 5173)]
        # The second descriptor is still open outside TCP. It must veto even a very old scope.
        items, state = self.p.run(state, 20_000.0)
        self.assertEqual(items[0]["verdict"], "flag")
        os.unlink(os.path.join(self.p.root, "20", "fd", "4"))
        self.assert_due_after(state, 20_000, int(CFG["server_idle_h"] * 3600))

    def test_waiting_starts_over_when_it_changes(self):
        self.p.add(20, MANAGER, "sleep", scope(), start=100)
        _, state = self.p.run({}, 10_000.0)
        shutil.rmtree(os.path.join(self.p.root, "20"))
        self.p.add(21, MANAGER, "sleep", scope(), start=200)      # a different set of processes: a new key
        items, state = self.p.run(state, 12_000.0)
        self.assertFalse(s.ready(items[0], 12_000.0))
        # A sampling gap alone would defer for just ten minutes.
        self.assert_due_after(state, 12_000, int(CFG["leftover_min"] * 60))

    def test_orphaned_agent_is_flagged(self):
        self.p.add(20, MANAGER, "claude", scope(), argv=["/home/alice/.local/bin/claude"])
        items, _ = self.p.run({}, 99_999.0, t3={"running": True, "since": 1.0, "known": set()})
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("orphan-session", "flag")])


class Zombies(Base):
    def test_container_without_init(self):
        cg = f"{APP}/docker-{'a' * 64}.scope"
        self.p.add(40, MANAGER, "sleep", cg, nspid=1, puid=100000)
        for z in (41, 42, 43):
            self.p.add(z, 40, "yes", cg, state="Z", start=0, puid=100000)
        items, _ = self.p.run({}, 10_000.0)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("zombies", "flag")])
        self.assertIn("--init", items[0]["fix"])
        self.assertEqual(items[0]["count"], 3)

    def test_ordinary_parent_gets_a_reminder_and_young_ones_wait(self):
        self.p.add(50, MANAGER, "python3", f"{APP}/run-p1-i2.scope")
        self.p.add(51, 50, "worker", f"{APP}/run-p1-i2.scope", state="Z", start=int(9_990 * HZ))
        items, _ = self.p.run({}, 10_000.0)
        self.assertEqual(items, [])
        items, _ = self.p.run({}, 10_000.0 + CFG["zombie_min"] * 60)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("zombies", "auto")])
        self.assertEqual(s.public_item(items[0], 0)["pid"], 50)


class Checks(Base):
    def test_stuck_check_is_flagged_never_stopped(self):
        self.p.add(60, MANAGER, "MainThread", f"{APP}/run-p1-i2.scope", argv=["node", "node_modules/.bin/vitest", "run"])
        items, state = self.p.run({}, 10_000.0)
        self.assertEqual(items, [])
        items, _ = self.p.run(state, 10_000.0 + CFG["check_quiet_min"] * 60)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("stuck-check", "flag")])

    def test_moving_or_queued_check_is_fine(self):
        self.p.add(60, MANAGER, "MainThread", f"{APP}/run-p1-i2.scope", argv=["node", "node_modules/.bin/vitest", "run"],
                   state="T")
        _, state = self.p.run({}, 10_000.0)
        items, _ = self.p.run(state, 10_000.0 + CFG["check_quiet_min"] * 60)
        self.assertEqual(items, [])


class JobContainers(Base):
    BOOT = 5000          # the client started 100 s after boot (tick 100*HZ); its container 10 s later
    CLIENT = f"4242:{100 * HZ}"

    def job(self, labels, image="node:24", started=5110.0):
        return {"cid": "b" * 64, "name": "jolly_test", "image": image, "labels": labels, "mem": 5 << 20,
                "started": started}

    def run_job(self, c, state=None, now=10_000.0, alive=False, **kw):
        return self.p.run(state or {}, now, containers=[c], alive=lambda *a: alive, boot=self.BOOT, **kw)

    def test_client_gone(self):
        c = self.job({"treehouse.job": "1", "treehouse.client": self.CLIENT})
        items, state = self.run_job(c)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("job-container", "auto")])
        self.assertFalse(s.ready(items[0], 10_000.0))
        later = 10_000.0 + CFG["job_orphan_min"] * 60
        items, _ = self.run_job(c, state, later)
        self.assertTrue(s.ready(items[0], later))

    def test_never_without_proof(self):
        for labels, alive in (({"treehouse.job": "1", "treehouse.client": self.CLIENT}, True),    # still running
                              ({"treehouse.job": "1"}, False),                                   # no client recorded
                              ({"treehouse.client": self.CLIENT}, False),                        # not a job container
                              ({"treehouse.job": "1", "treehouse.client": "x;rm"}, False)):       # garbage
            items, _ = self.run_job(self.job(labels), alive=alive)
            self.assertEqual(items, [], labels)
        items, _ = self.run_job(self.job({"treehouse.job": "1", "treehouse.client": self.CLIENT}, image="postgres:17"))
        self.assertEqual([i["verdict"] for i in items], ["flag"])
        items, _ = self.run_job(self.job({"treehouse.job": "1", "treehouse.client": self.CLIENT}), keep={"jolly_test"})
        self.assertEqual(items, [])

    def test_started_again_later_belongs_to_whoever_started_it(self):
        # `docker start web` hours after the run ended (or after a reboot): the old label is no proof any more
        for started in (9000.0, 0.0, 4000.0):
            c = self.job({"treehouse.job": "1", "treehouse.client": self.CLIENT}, started=started)
            self.assertEqual(self.run_job(c)[0], [], started)


class ReviewCases(Base):
    """Cases an independent review found: none of these may ever be ready to stop."""

    def test_an_exiting_member_cannot_hide_the_others_work(self):
        self.p.add(20, MANAGER, "python3", scope(), cpu=0)
        self.p.add(21, MANAGER, "worker", scope(), cpu=60_000)
        _, state = self.p.run({}, 10_000.0)
        shutil.rmtree(os.path.join(self.p.root, "21"))         # exits: its ticks drop out of any total
        shutil.rmtree(os.path.join(self.p.root, "20"))
        self.p.add(20, MANAGER, "python3", scope(), cpu=HZ * 60)  # while this one worked a whole minute
        items, state = self.p.run(state, 10_120.0)
        self.assertFalse(any(s.ready(i, 10_120.0 + 900) for i in items))
        self.assertGreaterEqual(state["scopes"][next(iter(state["scopes"]))]["busy"], 10_120.0)

    def test_work_in_short_lived_children_counts(self):
        d = os.path.join(self.p.root, "20")
        self.p.add(20, MANAGER, "loop.sh", scope())
        _, state = self.p.run({}, 10_000.0)
        with open(os.path.join(d, "stat")) as f:                    # its children used 30 s and exited
            fields = f.read().split()
        fields[15] = str(30 * HZ)                                   # cutime
        with open(os.path.join(d, "stat"), "w") as f:
            f.write(" ".join(fields) + "\n")
        items, _ = self.p.run(state, 10_120.0)
        self.assertEqual([i["verdict"] for i in items], ["flag"])

    def test_a_long_gap_between_looks_counts_as_busy(self):
        self.p.add(20, MANAGER, "sleep", scope())
        _, state = self.p.run({}, 10_000.0)
        items, _ = self.p.run(state, 10_000.0 + 5 * 3600)
        self.assertFalse(s.ready(items[0], 10_000.0 + 5 * 3600))

    def test_unrecognised_agent_left_by_a_t3_restart(self):
        # T3 restarted: its agent's parent is now systemd, and nothing knows "newagent" by name
        self.p.add(20, MANAGER, "newagent", scope("t3code-acp-1a2b3c4d.scope"))
        items, _ = self.p.run(t3={"running": True, "since": 1.0, "known": set()})
        self.assertEqual([i["verdict"] for i in items], ["flag"])

    def test_outbound_only_connections_wait_like_a_server(self):
        self.p.add(20, MANAGER, "cloudflared", scope(), socks=[901])
        self.p.conn(901, 41234)                                     # its own tunnel connection
        items, state = self.p.run()
        self.assertEqual([i["rule"] for i in items], ["leftover-server"])
        for t in range(10_600, 17_201, 600):  # still connected at the two-hour deadline
            items, state = self.p.run(state, t)
            self.assertFalse(s.ready(items[0], t))

    def test_terminal_scopes_with_odd_names(self):
        self.p.add(20, MANAGER, "bash", scope("t3code-terminal-abcdef-1a2b3c4d.scope"))
        self.assertEqual(self.p.run()[0], [])

    def test_gemini_relaunched_with_node_flags_is_an_agent(self):
        import sbagents
        self.assertEqual(sbagents.which("node", ["node", "--max-old-space-size=8192",
                                                 "/usr/lib/node_modules/@google/gemini-cli/dist/index.js"]), "gemini")
        self.p.add(20, MANAGER, "node", scope("t3code-gemini-1a2b3c4d.scope"),
                   argv=["node", "--max-old-space-size=8192", "/x/@google/gemini-cli/dist/index.js"])
        items, _ = self.p.run({}, 99_999.0, t3={"running": True, "since": 1.0, "known": set()})
        self.assertEqual([i["rule"] for i in items], ["orphan-session"])


class Invariants(unittest.TestCase):
    def test_nothing_with_a_sign_of_life_is_ever_ready(self):
        # At the actual stop deadline, a new connection or CPU work must veto a
        # stop. A first observation always defers it, even if this check breaks.
        now = 10_000
        scope = {"unit": "t3code-claude-0511d4b5.scope", "provider": "claude", "uid": UID,
                 "pids": [20], "key": "k", "alive": False, "ticks": {"20:100": 1}, "rss": 1,
                 "comms": ["node"], "tty": False, "personal": [], "database": [], "ports": [5173]}
        prev = {"dead": 1, "busy": 1, "client": 1, "ts": now - 120, "ticks": scope["ticks"]}
        idle, _ = s.decide_scope(scope, prev, now, CFG, {})
        self.assertTrue(s.ready(idle, now))
        for change in ({"clients": 1}, {"outbound": 1}, {"ticks": {"20:100": 2 * HZ}},
                       {"tty": True}, {"personal": ["vim"]}, {"database": ["postgres"]}, {"net_known": False},
                       {"alive": True, "orphaned_agent": []}):
            with self.subTest(change=change):
                item, _ = s.decide_scope({**scope, **change}, prev, now, CFG, {})
                self.assertFalse(item and s.ready(item, now))
        kept, _ = s.decide_scope(scope, prev, now, CFG, {}, {"node"})
        self.assertIsNone(kept)


class ServiceAdvice(Base):
    def set_io(self, pid, text="read_bytes: 1024\nwrite_bytes: 4096\n", logical="rchar: 4096\nwchar: 2048"):
        with open(os.path.join(self.p.root, str(pid), "io"), "w") as f:
            f.write(logical + "\n" + text)

    def test_idle_advice_follows_real_listener_and_resets_after_activity(self):
        self.p.add(25, MANAGER, "node", f"{APP}/sb-notes.service", socks=[100])
        self.p.listen(100, 9000)
        self.set_io(25)
        procs = self.p.procs()
        tcp = s.tcp_table(self.p.root)
        state = {}
        unit = "sb-notes.service"
        meta = "ExecStart=node app.js\nX-Treehouse-Importance=safe-to-stop\n"
        now = 10000

        def sample(raw=meta, keep=(), tick=120, uid=UID):
            nonlocal state, now
            now += tick
            with mock.patch.object(s.sbrunning, "_read_owned", return_value=raw):
                state = s.service_advice(uid, "unused", procs, [], keep, state, now, CFG, tcp,
                                         "net:[1]", 1, self.p.root)
            return [r["advice"] for r in state.values() if "advice" in r]

        # At the longest valid observation interval advice must still wait two hours.
        for _ in range(24):
            self.assertFalse(sample(tick=300))
        self.assertEqual(sample(tick=300)[0], {"name": "notes", "kind": "server", "reason": "This server is marked safe to stop.",
            "usage": {"uptimeSeconds": int(now - (1 + 100 / HZ)), "rssMiB": 1000 * s.PAGE // (1 << 20)},
            "recovery": "box serve start notes", "evidence": "No connections in 25 checks over 120 minutes."})
        previous = state
        # A listener can be waiting on a backup with negligible CPU and no client.
        # Reset, malformed and incomplete samples cannot count as inactivity either.
        for usage in ({"text": "read_bytes: 2048000\nwrite_bytes: 4096"},
                      {"text": "read_bytes: 1024\nwrite_bytes: 2097152"},
                      {"text": "read_bytes: 0\nwrite_bytes: 0"},
                      {"text": "read_bytes: 0"},
                      {"text": "read_bytes: x\nwrite_bytes: 4096"},
                      # Cached reads can finish between checks without any disk traffic.
                      {"logical": "rchar: 2097152\nwchar: 2048"},
                      {"logical": "rchar: 0\nwchar: 0"},
                      {"logical": "rchar: 4096"},
                      {"logical": "rchar: 4096\nwchar: x"}):
            state, now = previous, previous[unit]["ts"]
            self.set_io(25, **usage)
            self.assertFalse(sample(), usage)
            self.set_io(25)
            self.assertFalse(sample())
        # A small heartbeat and a modest log reported in both counters stay below the limit.
        for written in (8192, 524288):
            state, now = previous, previous[unit]["ts"]
            self.set_io(25, f"read_bytes: 1024\nwrite_bytes: {written}", f"rchar: 8192\nwchar: {written}")
            self.assertTrue(sample())
        self.set_io(25)
        for counter in ("io_bytes", "io_chars"):
            with mock.patch.dict(previous[unit]):
                previous[unit].pop(counter)
                state, now = previous, previous[unit]["ts"]
                self.assertFalse(sample())
        for kw in ({"keep": {"notes"}}, {"raw": meta + "X-Treehouse-KeepRunning=yes\n"},
                   {"raw": meta + "X-Treehouse-Importance=important\n"}, {"uid": OTHER}, {"tick": 901}):
            state, now = previous, previous[unit]["ts"]
            self.assertFalse(sample(**kw))
        # Old TCP-only observations cannot carry their quiet time across an upgrade.
        with mock.patch.dict(previous[unit]):
            previous[unit].pop("sockets")
            state, now = previous, previous[unit]["ts"]
            self.assertFalse(sample())
        unseen = os.path.join(self.p.root, "25", "fd", "4")
        os.symlink("socket:[102]", unseen)
        state, now = previous, previous[unit]["ts"]
        self.assertFalse(sample())
        os.unlink(unseen)
        self.assertFalse(sample())
        for change in ("client", "cpu", "restart", "dependency"):
            state, now = previous, previous[unit]["ts"]
            with mock.patch.dict(tcp), mock.patch.dict(procs[25]):
                if change == "client":
                    tcp[101] = ("01", 9000, "")
                elif change == "cpu":
                    procs[25]["cpu_all"] += 2 * HZ
                elif change == "restart":
                    procs[25]["start"] += 1
                else:
                    tcp[100] = ("01", 40000, "")
                self.assertFalse(sample(), change)
            self.assertFalse(sample(), change)  # Back to normal still needs a new observation window.

        state, now = previous, previous[unit]["ts"]
        with mock.patch.object(s, "netns", return_value=None):
            self.assertFalse(sample())
        state, now = previous, previous[unit]["ts"]
        os.remove(os.path.join(self.p.root, "net", "tcp6"))
        tcp = s.tcp_table(self.p.root)
        self.assertFalse(sample())

    def test_only_observed_standalone_containers_can_be_recommended(self):
        import sbdbidle
        cid = "a" * 64
        self.p.add(55, MANAGER, "postgres", f"{APP}/docker-{cid}.scope", nspid=1, netns="net:[99]")
        self.set_io(55)
        procs = self.p.procs()
        unix = os.path.join(self.p.root, "55", "net", "unix")
        os.makedirs(os.path.dirname(unix))
        with open(unix, "w") as f:
            f.write("Num RefCount Protocol Flags Type St Inode Path\n")
        c = {"cid": cid, "name": "notes-db", "image": "postgres:17", "started": 100, "labels": {}}
        state = {}
        with mock.patch.object(s.sbrunning, "_read_owned", return_value='{"AutoRemove":false,"RestartPolicy":{"Name":"no"}}'), \
                mock.patch.object(sbdbidle, "tcp_sockets", return_value=[(("", 5432), ("", 0), "0A")]) as sockets:
            def sample(i):
                return s.service_advice(UID, "unused", procs, [c], set(), state, 10000 + i * 120,
                                        CFG, {}, "net:[1]", 1, self.p.root)
            for i in range(0, 61, 2):
                state = sample(i)
            advice = next(iter(state.values()))["advice"]
            self.assertEqual((advice["kind"], advice["recovery"]), ("database", "docker start notes-db"))
            self.assertEqual(advice["usage"]["uptimeSeconds"], 17100)
            self.set_io(55, "read_bytes: 0\nwrite_bytes: 10000000")
            self.assertFalse(any("advice" in r for r in sample(61).values()))
            self.set_io(55, logical="rchar: 4096\nwchar: 2097152")
            self.assertFalse(any("advice" in r for r in sample(61).values()))
            self.set_io(55)
            for labels in ({"com.docker.compose.project": "app"}, {"treehouse.keep-running": "yes"}):
                c["labels"] = labels
                self.assertFalse(sample(61))
            c["labels"] = {}
            # An upgrade cannot count TCP-only observations as evidence of local inactivity.
            old = {k: {field: v[field] for field in ("ticks", "ts", "ports", "name", "since", "checks")}
                   for k, v in state.items()}
            with mock.patch.dict(state, old):
                self.assertFalse(any("advice" in r for r in sample(61).values()))
            with open(unix, "a") as f:
                f.write("0000000000000000: 00000003 00000000 00000000 0001 03 123 /run/db.sock\n")
            self.assertFalse(sample(61))
            with open(unix, "w") as f:
                f.write("Num RefCount Protocol Flags Type St Inode Path\n")
            sockets.return_value = None
            self.assertFalse(sample(61))


def write_json(path, data, mode=0o644, owner=None):
    with open(path, "w") as f:
        json.dump(data, f)


def load_janitor():
    loader = importlib.machinery.SourceFileLoader("sbjanitor_sweep", os.path.join(ROOT, "lib", "sharedbox-janitor"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbjanitor_sweep", loader))
    loader.exec_module(mod)
    return mod


class TheSwitch(Base):
    """`sharedbox-janitor sweep` acts only with JANITOR_MODE=act, never in hackathon mode, and writes each account's
    report readable by that account alone."""

    def sweep(self, mode, hackathon=False, change=None):
        import pwd
        import sbmsg
        j = load_janitor()
        tmp = tempfile.mkdtemp(prefix="sbsweep-state-")
        self.addCleanup(shutil.rmtree, tmp, True)
        pw = pwd.struct_passwd(("ada", "x", UID, UID, "", tmp, "/bin/sh"))
        calls = []
        procs = self.p.procs()
        clock = [10_000.0]
        boot = "boot-1"
        with (
            mock.patch.multiple(j, SWEEP_DIR=tmp, SWEEP_STATE=os.path.join(tmp, "sweep.json"),
                                SWEEP_LOG=os.path.join(tmp, "log.jsonl"), SWEEP_SUMMARY=os.path.join(tmp, "summary.json"),
                                sweep_accounts=lambda cfg: {UID: pw},
                                as_account=lambda pw, argv, timeout=120: calls.append((pw.pw_uid, argv)) or (0, "")),
            mock.patch.multiple(j.sb, USER_STATE=tmp, write_json=write_json, log_event=lambda *a, **k: None),
            mock.patch.object(sbmsg, "primary_owners", return_value={}),
            mock.patch.object(sbmsg, "private_gid", return_value=UID),
            mock.patch.object(j.pwd, "getpwnam", lambda name: pw if change != "before-action"
                              else pwd.struct_passwd((name, "x", OTHER, *pw[3:]))),
            mock.patch.multiple(s, read_procs=lambda uids, proc="/proc": procs,
                                netns=lambda pid, proc="/proc": "net:[1]", tcp_table=lambda proc="/proc": {},
                                boot_id=lambda proc="/proc": boot, boot_time=lambda proc="/proc": 0,
                                fd_facts=lambda pid, proc="/proc", deleted=False: (set(), [], True)),
            mock.patch.object(j.time, "time", lambda: clock[0]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for i in range(4):  # first sighting and three ten-minute samples reach the 30-minute deadline
                if i == 3:
                    if change == "account":
                        pw = pwd.struct_passwd(("new-owner", *pw[1:]))
                    elif change == "reboot":
                        boot = "boot-2"
                j.cmd_sweep({"JANITOR_MODE": mode, "HACKATHON": "1" if hackathon else ""},
                            mock.Mock(dry_run=False, state=None))
                clock[0] += 600
        with open(os.path.join(tmp, pw.pw_name, "janitor.json")) as f:
            return calls, json.load(f)

    def test_group_snapshot_is_per_pass_and_retires_stale_advice(self):
        import sbmsg
        from types import SimpleNamespace
        j = load_janitor()
        users = {uid: SimpleNamespace(pw_name=f"u{uid}", pw_uid=uid, pw_gid=uid, pw_dir=f"/home/u{uid}")
                 for uid in range(UID, UID + 30)}
        accounts = list(users.values())
        modes = {}
        advice = {UID: [{"name": "notes"}]}

        def save(path, data, mode, owner=None):
            modes[path] = mode, owner
            if path.endswith("/service-idle.json"):
                write_json(path, data, mode, owner)

        path = os.path.join(self.p.root, f"u{UID}", "service-idle.json")
        report = os.path.join(os.path.dirname(path), "janitor.json")
        with mock.patch.object(j.sb, "USER_STATE", self.p.root), mock.patch.object(j.sb, "write_json", save), \
                mock.patch.object(j, "sweep_grant_read"), \
                mock.patch.object(sbmsg.pwd, "getpwall", return_value=accounts) as census, \
                mock.patch.object(sbmsg.pwd, "getpwnam", side_effect=lambda name: users[int(name[1:])]), \
                mock.patch.object(sbmsg.grp, "getgrgid",
                                  side_effect=lambda gid: SimpleNamespace(gr_name=f"u{gid}", gr_mem=[])):
            j.sweep_publish(CFG, users, {}, [], 10000, advice)
            self.assertEqual(census.call_count, 1)
            self.assertEqual([p for p in modes if p.endswith("/service-idle.json")], [path])
            self.assertEqual(modes[path], (0o640, (0, UID)))
            with open(path) as f:
                self.assertEqual(json.load(f)["items"], advice[UID])
            accounts.append(SimpleNamespace(pw_gid=UID))  # a new member, even outside Treehouse
            j.sweep_publish(CFG, users, {}, [], 10120, advice)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(modes[report], (0o600, (0, 0)))
            accounts.pop()
            census.side_effect = PermissionError
            j.sweep_publish(CFG, users, {}, [], 10240, advice)
            self.assertFalse(os.path.exists(path))

    def test_index_retains_cross_slice_parents_and_descendant_cpu(self):
        self.p.add(20, MANAGER, "build", APP, cpu=3)
        other = f"/user.slice/user-{OTHER}.slice/session-2.scope"
        self.p.add(21, 20, "compiler", other, puid=OTHER, cpu=7)
        self.p.add(22, 21, "child", APP, state="Z")
        procs = self.p.procs()
        index = s.ProcessIndex(procs)
        local = index.by_uid[UID]
        self.assertNotIn(21, local)
        checks = s.check_facts(local, UID, lambda argv: argv[0] == "build" and "build", index)
        self.assertEqual([c["cpu"] for c in checks], [10])
        zombie = s.zombie_facts(local, UID, 0, 10000, index)[0]
        self.assertEqual((zombie["pcomm"], zombie["puid"]), ("compiler", OTHER))
        self.assertEqual(s.decide_zombies(zombie, 10000, CFG, UID)["verdict"], "flag")

    def test_new_account_or_boot_cannot_inherit_a_ready_timer(self):
        self.p.add(20, MANAGER, "ssh", scope())
        for change in ("account", "reboot"):
            calls, report = self.sweep("act", change=change)
            self.assertEqual(calls, [])
            self.assertGreater(report["items"][0]["in"], 0)
        calls, report = self.sweep("act", change="before-action")
        self.assertEqual(calls, [])
        self.assertEqual(report["items"][0]["in"], 0)  # eligible until the account changed

    def test_report_mode_never_acts(self):
        self.p.add(20, MANAGER, "ssh", scope())
        calls, rep = self.sweep("report")
        self.assertEqual(calls, [])
        self.assertEqual(rep["mode"], "report")
        self.assertEqual([i["verdict"] for i in rep["items"]], ["auto"])
        self.assertEqual(rep["items"][0]["in"], 0)    # it would act now

    def test_hackathon_never_acts(self):
        self.p.add(20, MANAGER, "ssh", scope())
        self.assertEqual(self.sweep("act", hackathon=True)[0], [])

    def test_act_mode_stops_the_scope_as_its_account(self):
        self.p.add(20, MANAGER, "ssh", scope())
        calls, rep = self.sweep("act")
        self.assertEqual(calls, [(UID, ["systemctl", "--user", "stop", "--", "t3code-claude-0511d4b5.scope"])])
        self.assertTrue(any(d.get("done") for d in rep["done"]))

    def test_act_mode_leaves_live_sessions_alone(self):
        self.p.add(10, T3, "claude", scope(), argv=["/home/alice/.local/bin/claude"])
        self.p.add(20, MANAGER, "ssh", scope())
        calls, rep = self.sweep("act")
        self.assertEqual(calls, [])
        self.assertEqual(rep["items"], [])


class Settings(unittest.TestCase):
    def test_unknown_values_fall_back_safely(self):
        self.assertEqual(s.settings({"JANITOR_MODE": "yes please"})["mode"], "report")
        self.assertEqual(s.settings({})["mode"], "report")
        self.assertEqual(s.settings({"JANITOR_LEFTOVER_MIN": "1"})["leftover_min"], 10)   # floor
        self.assertEqual(s.settings({"JANITOR_LEFTOVER_MIN": "zz"})["leftover_min"], 30)


if __name__ == "__main__":
    unittest.main()
