"""The smart janitor (lib/sbsweep.py, `sharedbox-janitor sweep`): every rule on made-up machines, the "never touch"
cases first, a randomised check that nothing with a sign of life is ever ready to stop, and the switch: report mode
never acts. A fake /proc stands in for the machine; no root, no processes are signalled.
    python3 -m unittest tests.test_sweep -v"""

import contextlib
import importlib.machinery
import io
import importlib.util
import json
import os
import random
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
        with open(os.path.join(self.root, "net", "tcp"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def procs(self):
        self.write_net()
        return s.read_procs({UID, OTHER}, self.root)

    def run(self, state=None, now=10_000.0, t3=None, keep=frozenset(), cfg=CFG, containers=(), alive=None, boot=0):
        procs = self.procs()
        return s.account_pass(UID, "/nonexistent", procs, state or {}, now, cfg,
                              t3 if t3 is not None else {"running": True, "since": 0.0, "known": set()},
                              keep, s.tcp_table(self.root), "net:[1]", self.root, containers=containers,
                              alive=alive, classify=sbcheckq.classify, boot=boot)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def scope(name="t3code-claude-0511d4b5.scope"):
    return f"{AGENTS}/{name}"


class Base(unittest.TestCase):
    def setUp(self):
        self.p = FakeProc()
        self.addCleanup(self.p.cleanup)

    def until_ready(self, state=None, start=10_000.0, step=120, cpu_of=None, **kw):
        """Run passes every `step` seconds for up to 6 hours: (items of the last pass, its time, state)."""
        state, now = state or {}, start
        items = []
        for _ in range(int(6 * 3600 / step)):
            items, state = self.p.run(state, now, **kw)
            if any(s.ready(i, now) for i in items):
                break
            now += step
        return items, now, state


class NeverTouch(Base):
    def test_live_agent_session_and_everything_it_started(self):
        self.p.add(10, T3, "claude", scope(), argv=["/home/alice/.local/bin/claude"])
        self.p.add(11, 10, "MainThread", scope(), argv=["node", "vite"])
        self.p.add(12, MANAGER, "ssh", scope(), argv=["ssh: /home/alice/.ssh/cm-1 [mux]"])  # adopted, same scope
        items, _, _ = self.until_ready()
        self.assertEqual(items, [])

    def test_unknown_agent_started_by_t3(self):
        # a provider treehouse doesn't know by name: its parent is T3 (outside the scope, not systemd): alive
        self.p.add(10, T3, "newagent", scope("t3code-muse-1a2b3c4d.scope"))
        self.p.add(11, 10, "sleep", scope("t3code-muse-1a2b3c4d.scope"))
        self.assertEqual(self.until_ready()[0], [])

    def test_agent_t3_lists_as_its_own(self):
        self.p.add(10, MANAGER, "newagent", scope("t3code-muse-1a2b3c4d.scope"), start=555)
        items, _, _ = self.until_ready(t3={"running": True, "since": 0, "known": {(10, 555)}})
        self.assertEqual(items, [])

    def test_only_agent_session_scopes_are_judged(self):
        for n, unit in enumerate(("sb-myapp.service", "session-4.scope", "tmux-spawn-1.scope", "run-p1-i2.scope",
                                  "t3code-terminal-1a2b3c4d.scope", "t3code-preview-1a2b3c4d.scope",
                                  "docker.service")):
            self.p.add(100 + n, MANAGER, "sleep", f"{APP}/{unit}")
        self.assertEqual(self.until_ready()[0], [])

    def test_without_the_accounts_manager_nothing_looks_dead(self):
        shutil.rmtree(os.path.join(self.p.root, str(MANAGER)))
        self.p.add(20, MANAGER, "sleep", scope())
        self.assertEqual(self.until_ready()[0], [])

    def test_other_accounts_are_not_read(self):
        self.p.add(20, 1, "sleep", f"/user.slice/user-{OTHER}.slice/user@{OTHER}.service/app.slice/"
                                   "t3code-claude-0511d4b5.scope", puid=OTHER)
        items, _ = self.p.run()
        self.assertEqual(items, [])
        self.assertNotIn(20, {p for p, r in self.p.procs().items() if r["uid"] == UID})

    def test_system_processes_are_never_read(self):
        self.p.add(30, 1, "sleep", "/system.slice/t3code-claude-0511d4b5.scope", puid=0)
        self.assertNotIn(30, self.p.procs())

    def test_maybe_used_by_a_person_is_only_shown(self):
        cases = {"tty": dict(tty=34816), "tmux": dict(comm="tmux: server"), "vim": dict(comm="nvim"),
                 "database": dict(comm="postgres"), "netns": dict(netns="net:[99]")}
        for name, kw in cases.items():
            with self.subTest(name):
                p = FakeProc()
                self.addCleanup(p.cleanup)
                comm = kw.pop("comm", "sleep")
                p.add(20, MANAGER, comm, scope(), **kw)
                self.p = p
                items, _, _ = self.until_ready()
                self.assertEqual([i["verdict"] for i in items], ["flag"])
                self.assertFalse(s.ready(items[0], 99e9))

    def test_keep_list(self):
        self.p.add(20, MANAGER, "sleep", scope())
        self.assertEqual(self.until_ready(keep={"t3code-claude-0511d4b5.scope"})[0], [])
        self.assertEqual(self.until_ready(keep={"sleep"})[0], [])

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
        items, _, _ = self.until_ready(t3={"running": False, "since": 0, "known": set()})
        self.assertEqual([i["verdict"] for i in items], ["flag"])


class Leftovers(Base):
    def test_dead_session_waits_its_time_then_is_ready(self):
        self.p.add(20, MANAGER, "ssh", scope(), argv=["ssh: /home/alice/.ssh/cm-1 [mux]"])
        items, state = self.p.run({}, 10_000.0)
        self.assertEqual([(i["rule"], i["verdict"]) for i in items], [("leftover", "auto")])
        self.assertFalse(s.ready(items[0], 10_000.0))               # never on the pass that first finds it
        items, now, _ = self.until_ready(state, 10_120.0)
        self.assertTrue(s.ready(items[0], now))
        self.assertGreaterEqual(now - 10_000.0, CFG["leftover_min"] * 60)
        pub = s.public_item(items[0], now)
        self.assertEqual(pub["unit"], "t3code-claude-0511d4b5.scope")
        self.assertNotIn("key", pub)

    def test_server_waits_for_nobody_connecting(self):
        self.p.add(20, MANAGER, "MainThread", scope(), argv=["node", "vite"], socks=[777, 778])
        self.p.listen(777, 5173)
        self.p.conn(778, 5173)
        items, state = self.p.run({}, 10_000.0)
        self.assertEqual(items[0]["rule"], "leftover-server")
        self.assertEqual(items[0]["ports"], [5173])
        self.p.tcp = [(777, "0A", 5173)]      # the visitor left
        items, now, _ = self.until_ready(state, 10_120.0)
        self.assertGreaterEqual(now - 10_000.0, CFG["server_idle_h"] * 3600)
        self.assertTrue(s.ready(items[0], now))

    def test_waiting_starts_over_when_it_changes(self):
        self.p.add(20, MANAGER, "sleep", scope(), start=100)
        _, state = self.p.run({}, 10_000.0)
        shutil.rmtree(os.path.join(self.p.root, "20"))
        self.p.add(21, MANAGER, "sleep", scope(), start=200)      # a different set of processes: a new key
        items, _ = self.p.run(state, 12_000.0)
        self.assertFalse(s.ready(items[0], 12_000.0))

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
        items, _, _ = self.until_ready(t3={"running": True, "since": 1.0, "known": set()})
        self.assertEqual([i["verdict"] for i in items], ["flag"])

    def test_outbound_only_connections_wait_like_a_server(self):
        self.p.add(20, MANAGER, "cloudflared", scope(), socks=[901])
        self.p.conn(901, 41234)                                     # its own tunnel connection
        items, now, _ = self.until_ready()
        self.assertEqual([i["rule"] for i in items], ["leftover-server"])
        self.assertFalse(any(s.ready(i, now) for i in items))      # 6 hours connected: never ready

    def test_terminal_scopes_with_odd_names(self):
        self.p.add(20, MANAGER, "bash", scope("t3code-terminal-abcdef-1a2b3c4d.scope"))
        self.assertEqual(self.until_ready()[0], [])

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
        """10k random scopes: if any sign says someone may use it, it is never ready to stop, at any time."""
        rnd = random.Random(1234)
        for n in range(10_000):
            alive = rnd.random() < 0.3
            f = {"unit": "t3code-claude-0511d4b5.scope", "provider": rnd.choice(["claude", "acp", "codex"]),
                 "uid": UID, "pids": [1, 2], "key": f"k{n}", "alive": alive, "why_alive": ["x"] if alive else [],
                 "cpu": rnd.randint(0, 10**6), "rss": 1, "comms": [rnd.choice(["sleep", "ssh", "vim", "node"])],
                 "since": 0, "tty": rnd.random() < 0.2, "personal": ["vim"] if rnd.random() < 0.2 else [],
                 "database": ["postgres"] if rnd.random() < 0.1 else [], "orphaned_agent": [],
                 "ports": [5173] if rnd.random() < 0.3 else [], "clients": rnd.randint(0, 2),
                 "net_known": rnd.random() < 0.9}
            prev = {"dead": rnd.uniform(0, 5e4), "busy": rnd.uniform(0, 5e4), "client": rnd.uniform(0, 5e4),
                    "cpu": [rnd.uniform(0, 5e4), rnd.randint(0, 10**6)]} if rnd.random() < 0.8 else {}
            now = rnd.uniform(5e4, 1e6)
            t3 = {"running": rnd.random() < 0.8, "since": 0}
            keep = {"node"} if rnd.random() < 0.1 else set()
            it, _ = s.decide_scope(f, prev, now, CFG, t3, keep)
            if it is None:
                continue
            if alive or f["tty"] or f["personal"] or f["database"] or not f["net_known"] \
                    or ("node" in keep and "node" in f["comms"]):
                self.assertFalse(s.ready(it, now + 1e9), f)    # never, however long it waits
            if f["ports"] and f["clients"]:
                self.assertFalse(s.ready(it, now), f)          # someone connected this pass: its clock restarted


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

    def sweep(self, mode, hackathon=False, passes=40):
        import pwd
        j = load_janitor()
        tmp = tempfile.mkdtemp(prefix="sbsweep-state-")
        self.addCleanup(shutil.rmtree, tmp, True)
        me = pwd.getpwuid(os.getuid())
        pw = pwd.struct_passwd((me.pw_name, "x", UID, os.getgid(), "", tmp, "/bin/sh"))
        calls = []
        procs = self.p.procs()
        clock = [10_000.0]
        with mock.patch.object(j, "SWEEP_DIR", tmp), \
                mock.patch.object(j, "SWEEP_STATE", os.path.join(tmp, "sweep.json")), \
                mock.patch.object(j, "SWEEP_LOG", os.path.join(tmp, "log.jsonl")), \
                mock.patch.object(j, "SWEEP_SUMMARY", os.path.join(tmp, "summary.json")), \
                mock.patch.object(j.sb, "USER_STATE", tmp), \
                mock.patch.object(j, "sweep_accounts", lambda cfg: {UID: pw}), \
                mock.patch.object(j.sb, "write_json", write_json), \
                mock.patch.object(s, "read_procs", lambda uids, proc="/proc": procs), \
                mock.patch.object(s, "tcp_table", lambda proc="/proc": {}), \
                mock.patch.object(s, "boot_id", lambda proc="/proc": "boot-1"), \
                mock.patch.object(s, "boot_time", lambda proc="/proc": 0), \
                mock.patch.object(s, "fd_facts", lambda pid, proc="/proc", deleted=False: (set(), [], True)), \
                mock.patch.object(j, "as_account", lambda pw, argv, timeout=120: calls.append(argv) or (0, "")), \
                mock.patch.object(j.sb, "log_event", lambda *a, **k: None), \
                mock.patch.object(j.time, "time", lambda: clock[0]), \
                contextlib.redirect_stdout(io.StringIO()):
            for _ in range(passes):
                if calls:   # it was stopped: the scope is gone
                    procs = {k: v for k, v in procs.items() if not v["unit"].startswith("t3code-")}
                j.cmd_sweep({"JANITOR_MODE": mode, "HACKATHON": "1" if hackathon else ""},
                            mock.Mock(dry_run=False, state=None))
                clock[0] += 120
        with open(os.path.join(tmp, pw.pw_name, "janitor.json")) as f:
            return calls, json.load(f)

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
        self.assertIn(["systemctl", "--user", "stop", "--", "t3code-claude-0511d4b5.scope"], calls)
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
