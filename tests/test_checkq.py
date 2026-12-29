"""The check queue (lib/sbcheckq.py): which programs are heavy checks, and who runs next. Pure logic, no root."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import sbcheckq as q  # noqa: E402

NM = "/home/a/proj/node_modules"


class Classify(unittest.TestCase):
    def c(self, line, env=None):
        return q.classify(line.split(), env)

    def test_js_checks(self):
        cases = {
            f"node {NM}/.bin/vitest run": "vitest",
            f"node {NM}/vitest/vitest.mjs run src/a.test.ts": "vitest",
            f"node {NM}/.bin/vitest": "vitest",                      # no TTY: runs once
            f"/usr/local/bin/node {NM}/typescript/bin/tsc --noEmit -p .": "tsc",
            f"node {NM}/.bin/tsc -b": "tsc",
            f"node {NM}/@typescript/native-preview/bin/tsgo.js --noEmit": "tsgo",
            f"node --max-old-space-size=8192 {NM}/eslint/bin/eslint.js .": "eslint",
            f"node {NM}/@playwright/test/cli.js test --project=chromium": "playwright",
            f"node {NM}/next/dist/bin/next build": "next build",
            f"node {NM}/vite/bin/vite.js build": "vite build",
            f"node {NM}/jest/bin/jest.js --ci": "jest",
            f"node -r ts-node/register {NM}/mocha/bin/mocha.js": "mocha",
            "bun test": "bun test",
            "tsgo --noEmit": "tsgo",
        }
        for line, want in cases.items():
            self.assertEqual(self.c(line), want, line)

    def test_not_checks(self):
        for line in [
            f"node {NM}/.bin/vitest --watch", f"node {NM}/.bin/vitest dev", f"node {NM}/.bin/vitest --ui",
            f"node {NM}/.bin/tsc --watch", f"node {NM}/.bin/tsc -w", f"node {NM}/.bin/tsc --version",
            f"node {NM}/next/dist/bin/next dev", f"node {NM}/next/dist/bin/next start",
            f"node {NM}/vite/bin/vite.js", f"node {NM}/vite/bin/vite.js preview",
            f"node {NM}/@playwright/test/cli.js install chromium", f"node {NM}/@playwright/test/cli.js show-report",
            f"node {NM}/.bin/eslint --version", "node server.js", "node", "node -e 1", "bun run dev", "bun x vite",
            "/opt/sharedbox/agents/claude-code/current/bin/claude", "codex exec hi", "git status", "rg foo",
            f"node {NM}/.bin/biome check .", f"node {NM}/.bin/oxlint .", "bun test --watch",
        ]:
            self.assertIsNone(self.c(line), line)

    def test_python_rust_go(self):
        cases = {
            "python3 -m pytest -q tests": "pytest",
            "/home/a/.venv/bin/python3.12 -m pytest": "pytest",
            "python -m unittest discover -s tests": "unittest",
            "/home/a/.venv/bin/python /home/a/.venv/bin/pytest -x": "pytest",
            "pytest -n auto": "pytest",
            "cargo test --workspace": "cargo test",
            "cargo +nightly build --release": "cargo build",
            "cargo clippy --all-targets": "cargo clippy",
            "cargo nextest run": "cargo nextest",
            "go test ./...": "go test",
            "go build ./cmd/x": "go build",
        }
        for line, want in cases.items():
            self.assertEqual(self.c(line), want, line)
        for line in ["python3 -m pytest --collect-only", "python3 -m http.server", "python3 app.py", "cargo run",
                     "cargo fmt", "cargo --version", "go run .", "go mod tidy", "pytest --version", "go version",
                     "python3 -m pytest --version", "cargo nextest list"]:
            self.assertIsNone(self.c(line), line)

    def test_env_marks(self):
        self.assertEqual(self.c("bash ./build.sh", {"TREEHOUSE_CHECKQ": "job"}), "heavy bash")
        self.assertIsNone(self.c(f"node {NM}/.bin/vitest run", {"TREEHOUSE_CHECKQ": "off"}))

    def test_a_script_with_a_test_run_in_it_is_one(self):
        for cmd, want in (("python3 -m pytest -q > log 2>&1; tail log", "test"), ("cd app && npx vitest run\necho done", "test"),
                          ("echo pytest", None), ("npm run build && ls", None), ("echo 'open", None)):
            self.assertEqual(q.script_kind(["sh", "-c", cmd]), want, cmd)
        self.assertEqual(q.script_kind(["npx", "tsc", "--noEmit"]), "pure")

    def test_heavy_anywhere_doesnt_wait_for_a_full_queue(self):
        """A machine at twice its cores with free slots kept every test run."""
        import subprocess
        import tempfile
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as d:
            with open(d + "/box", "w") as f:
                f.write("#!/bin/sh\necho moved: \"$@\"\n")
            os.chmod(d + "/box", 0o755)
            env = {**os.environ, "PATH": d + ":" + os.environ["PATH"], "SHAREDBOX_LIB": root + "/lib", "TREEHOUSE_HEAVY_HERE": "",
                   "SHAREDBOX_REMOTE": "", "TREEHOUSE_ROUTE": "local"}
            got = subprocess.run([root + "/bin/sharedbox-heavy", "--anywhere", "--", "python3", "-m", "unittest", "x"], env=env,
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(got.stdout, "moved: run --anywhere -- python3 -m unittest x\n", got.stderr)

    def test_heavy_passes_only_local_ranking_hints(self):
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, TREEHOUSE_CHECKQ="off", TREEHOUSE_HEAVY_PLAIN="1", TREEHOUSE_HEAVY_HERE="1")
        run = [root + "/bin/sharedbox-heavy", "--frees", "17", "--priority", "urgent", "--", "sh", "-c",
               'echo "$TREEHOUSE_FREES $TREEHOUSE_PRIORITY"']
        got = subprocess.run(run, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(got.stdout, "17 urgent\n", got.stderr)

    def test_heavys_mark_is_for_one_process(self):
        """Chromium's crash handlers inherit the environment and detach: 22 of them once stood in line on an idle machine."""
        env = {"TREEHOUSE_CHECKQ": "job:41"}
        self.assertEqual(q.classify(["bash", "./build.sh"], env, 41), "heavy bash")
        self.assertIsNone(q.classify(["/x/chrome_crashpad_handler", "--monitor-self"], env, 42))
        self.assertIsNone(q.classify(["/x/chrome_crashpad_handler"], env))
        self.assertEqual(q.classify(["pytest"], env, 42), "pytest")      # what is a check by itself still is one

    def test_a_heavy_job_is_named_after_its_command(self):
        argv = ["python3", "-I", "/x/sharedbox-heavy-run", "7G", "/bin/bash", "-c", 'exec "$@"', "heavy", "/usr/bin/npx", "tsc"]
        self.assertEqual(q.classify(argv, {"TREEHOUSE_CHECKQ": "job:41"}, 41), "heavy npx")

    def turn(self, snaps, ppid=1):
        """What wait_turn says when the queue's state file reads as each of `snaps`, one a second, the last one for good
        (its queue goes on writing while it has no "ts")."""
        now = [1000.0]

        def read():
            snap = snaps[min(int(now[0]) - 1000, len(snaps) - 1)]
            return snap and {"slots": 4, "ts": int(now[0]), **snap}

        def pause(s):
            now[0] += 1
        got = q.wait_turn(41, read, lambda p: {"ppid": ppid if p == 41 else 1}, pause, lambda: now[0])
        return got, int(now[0]) - 1000

    def test_heavy_waits_for_its_turn(self):
        mine, other = {"pid": 41}, {"pid": 7}
        line = {"running": [other], "waiting": [mine]}
        self.assertEqual(self.turn([{"running": [other]}, line, {"running": [mine]}]), ("run", 2))
        self.assertEqual(self.turn([line] * 500 + [{"running": [mine]}]), ("run", 500))     # something else continued it: it stays in line
        self.assertEqual(self.turn([{"running": [other]}], ppid=7), ("run", 0))             # part of a check that runs
        for off in (None, {"slots": 0}, {"ts": 5}):                                         # no queue here, or a dead one
            self.assertEqual(self.turn([off]), ("none", 0))
        self.assertEqual(self.turn([{"running": [other]}])[0], "unlisted")

    def test_a_slow_queue_is_not_a_missing_one(self):
        """It gave up after 1.5 s, and a queue that was late then paused systemd-run after all."""
        slow = [{"running": [], "ts": 1000}] * 20
        self.assertEqual(self.turn([*slow, {"running": [], "waiting": [{"pid": 41}]}, {"running": [{"pid": 41}]}]), ("run", 21))
        self.assertEqual(self.turn([{"running": [], "ts": 1000}]), ("none", q.TURN_STALE + 1))

    def test_the_queue_never_pauses_systemd_run(self):
        """Paused with its connection to systemd open, it came back to a closed one and the job never ran."""
        env, rest = {"TREEHOUSE_CHECKQ": "job:41"}, ["/x/sharedbox-heavy-run", "7G", "/bin/bash", "-c", 'exec "$@"', "heavy", "cargo", "build"]
        self.assertIsNone(q.classify(["systemd-run", "--user", "--scope", "--", *rest], env, 41))
        self.assertEqual(q.classify(["python3", "-I", *rest], env, 41), "heavy cargo")
        self.assertEqual(q.classify(rest[2:], env, 41), "heavy cargo")      # without the program behind the job

    def test_a_heavy_job_that_started_something_is_past_its_turn(self):
        argv = ["python3", "-I", "/x/sharedbox-heavy-run", "7G", "pytest"]
        with tempfile.TemporaryDirectory() as proc:
            os.makedirs(proc + "/41/task/41")
            for kids, want in (("", True), ("99 ", False)):
                with open(proc + "/41/task/41/children", "w") as f:
                    f.write(kids)
                self.assertEqual(q.before_turn(41, argv, proc), want)
            self.assertFalse(q.before_turn(42, argv, proc))
            self.assertFalse(q.before_turn(41, ["pytest"], proc))

    def test_a_heavy_job_starts_nothing_before_its_turn(self):
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(q.__file__), "sharedbox-heavy-run")
        loader = importlib.machinery.SourceFileLoader("heavy_run_turn", path)
        run = importlib.util.module_from_spec(importlib.util.spec_from_loader("heavy_run_turn", loader))
        loader.exec_module(run)
        asked = []
        with mock.patch.object(q, "wait_turn", asked.append), mock.patch.object(run.os, "getuid", lambda: 1000), \
                mock.patch.object(run.signal, "signal"), mock.patch.dict(os.environ, TREEHOUSE_CHECKQ="off"):
            run.my_turn()
            os.environ["TREEHOUSE_CHECKQ"] = "job:1"        # the mark of the job this one is a part of
            run.my_turn()
            self.assertEqual(asked, [])
            os.environ["TREEHOUSE_CHECKQ"] = f"job:{os.getpid()}"
            run.my_turn()
            self.assertEqual(asked, [os.getpid()])
            # a queue started again meanwhile doesn't know it: it starts once more to be counted, and only once
            with mock.patch.object(q, "wait_turn", lambda pid: "unlisted"), \
                    mock.patch.object(run.os, "execv", side_effect=InterruptedError) as again:
                with self.assertRaises(InterruptedError):
                    run.my_turn()
                self.assertEqual(again.call_args.args[0], os.path.realpath(path))
                run.my_turn()
                again.assert_called_once()
                self.assertNotIn("TREEHOUSE_TURN_AGAIN", os.environ)

    def test_slots(self):
        self.assertEqual(q.slots({}, 8), 4)
        self.assertEqual(q.slots({}, 2), 2)
        self.assertEqual(q.slots({"CHECK_SLOTS": "auto"}, 32), 16)
        self.assertEqual(q.slots({"CHECK_SLOTS": "0"}, 8), 0)
        self.assertEqual(q.slots({"CHECK_SLOTS": "3"}, 8), 3)


class QueueOrder(unittest.TestCase):
    def test_fills_then_waits_then_admits_fairly(self):
        Q = q.Queue(2)
        self.assertEqual(Q.add(1, 1000, "vitest", 0), "run")
        self.assertEqual(Q.add(2, 1000, "tsc", 1), "run")
        self.assertEqual(Q.add(3, 1000, "eslint", 2), "wait")   # same account as the two running
        self.assertEqual(Q.add(4, 2000, "pytest", 3), "wait")   # another account, later
        self.assertEqual(Q.position(3), 1)
        self.assertEqual(Q.position(4), 2)
        self.assertEqual(Q.gone(1, 10), [4])                     # fewest running first: account 2000
        self.assertEqual(Q.gone(2, 11), [3])
        self.assertEqual(sorted(Q.running), [3, 4])
        self.assertEqual(Q.running[4]["waited"], 7)

    def test_no_jumping_the_line(self):
        Q = q.Queue(1)
        Q.add(1, 1000, "a", 0)
        Q.add(2, 1000, "b", 1)
        Q.running.clear()       # a slot frees but nobody was admitted yet
        self.assertEqual(Q.add(3, 1000, "c", 2), "wait")         # waits behind 2
        self.assertEqual(Q.admit(3), [2])

    def test_hold_max(self):
        Q = q.Queue(1, hold_max_s=100)
        Q.add(1, 1000, "cargo build", 0)
        self.assertEqual(Q.add(2, 1000, "vitest", 50), "wait")
        self.assertEqual(Q.admit(99), [])
        self.assertEqual(Q.admit(100), [2])                      # 1 stopped holding its slot

    def test_off_and_release(self):
        Q = q.Queue(0)
        self.assertEqual(Q.add(1, 1000, "x", 0), "run")
        Q = q.Queue(1)
        Q.add(1, 1000, "a", 0)
        Q.add(2, 1000, "b", 0)
        Q.release(2, 5)
        self.assertIn(2, Q.running)
        self.assertEqual(Q.snapshot(5)["holding"], 2)

    def test_snapshot_has_no_commands(self):
        Q = q.Queue(1)
        Q.add(1, 1000, "vitest", 0)
        snap = Q.snapshot(3)
        self.assertEqual(snap["running"], 1)
        self.assertNotIn("vitest", str(snap))
        self.assertNotIn("1000", str(snap))


class ScheduledChecks(unittest.TestCase):
    def test_cold_burst_and_lone_account_borrowing(self):
        for mode in ("off", "report", "on"):
            queue = q.Queue(12, mode=mode, headroom=True)
            for pid in range(24):
                self.assertEqual(queue.add(pid, 1, "batch", 0), "run" if pid < 12 else "wait")
            for pid in range(24, 27):
                self.assertEqual(queue.add(pid, pid, "terminal", 1, interactive=True), "wait")
            for pid in range(12):
                queue.gone(pid, 60)
            for pid in range(24, 27):
                self.assertEqual(queue.running[pid]["waited"], 59)
                queue.gone(pid, 62)
            for pid in range(12, 24):
                self.assertEqual(queue.running[pid]["since"], 60 if pid < 21 else 62)
                queue.gone(pid, queue.running[pid]["since"] + 60)
            self.assertFalse(queue.running or queue.waiting)

    def test_four_busy_accounts_get_equal_slots_at_each_refill(self):
        queue = q.Queue(12, mode="on")
        for uid in range(4):
            for pid in range(uid * 24, uid * 24 + 24):
                queue.add(pid, uid, "check", 0)
        for now in range(10, 80, 10):
            for pid in list(queue.running):
                queue.gone(pid, now)
            accounts = [r["uid"] for r in queue.running.values()]
            # The first account borrowed 12 slots at time zero and drains three rounds earlier.
            want = [3] * 4 if now <= 40 else [0, 4, 4, 4]
            self.assertEqual([accounts.count(uid) for uid in range(4)], want)

    def test_old_backlog_cannot_take_every_slot_from_new_accounts(self):
        for foreground in (False, True):
            queue = q.Queue(12, mode="on")
            for pid in range(180):
                queue.add(pid, 1, "batch", 0)
            for now in (60, 120, 180):
                for pid in list(queue.running):
                    queue.gone(pid, now)
            for pid in range(180, 183):
                queue.add(pid, pid, "check", 200, interactive=foreground)
            for pid in list(queue.running):
                queue.gone(pid, 240)
            for pid in range(180, 183):
                self.assertIn(pid, queue.running)
                self.assertEqual(queue.running[pid]["waited"], 40)

    def test_overnight_batch_ages_under_continuous_interactive_arrivals(self):
        queue = q.Queue(2, mode="on")
        queue.add(1, 1, "batch", 0)
        queue.add(2, 1, "batch", 0)
        queue.add(3, 1, "build", 1, 2)
        running = 2
        for now in range(2, 122):
            queue.add(10 + now, 2 + now % 4, "terminal", now, interactive=True)
            admitted = queue.gone(running, now)
            if not admitted:
                break
            running, = admitted
        self.assertEqual(now, 121)
        self.assertEqual(queue.gone(1, 122), [3])
        self.assertEqual(queue.used(122), 2)
        self.assertTrue(queue.gone(3, 132))

    def test_demand_and_expected_duration_are_both_needed_for_grace(self):
        for duration in (2, 15):
            queue = q.Queue(2, mode="on", headroom=True)
            queue.add(1, 1, "batch", 0)
            queue.add(2, 2, "terminal", duration - 1, interactive=True)
            queue.gone(2, duration)
            queue.gone(1, duration)
            queue.add(3, 1, "batch", duration)
            verdict = queue.add(4, 1, "batch", duration)
            self.assertEqual(verdict, "wait" if duration == 15 else "run")
            if verdict == "wait":
                queue.add(5, 2, "terminal", duration + 0.1, interactive=True)
                self.assertEqual(queue.admit(duration + 0.1), [5])


class Weights(unittest.TestCase):
    def w(self, line, ncpu=8, slots=4):
        argv = line.split()
        return q.weight(argv, q.classify(argv), ncpu, slots)

    def test_by_cores(self):
        for line, want in {
            f"node {NM}/.bin/tsc --noEmit": 1, "python3 -m unittest": 1, "pytest -q": 1, "pytest -n auto": 2,
            f"node {NM}/.bin/vitest run": 2, f"node {NM}/.bin/vitest run src/a.test.ts": 1,
            f"node {NM}/.bin/vitest run --maxWorkers=2": 1, f"node {NM}/.bin/jest -i": 1,
            f"node {NM}/.bin/tsc -p tsconfig.json": 1, "cargo build": 2, "cargo test -j 2": 1, "cargo test -j2": 1,
            "go test ./...": 2, "go test -p 1 ./...": 1, "cargo test -p core": 2,
        }.items():
            self.assertEqual(self.w(line), want, line)
        self.assertEqual(self.w("cargo build", 24, 12), 6)          # at most half
        self.assertEqual(self.w("cargo build", 2, 2), 1)
        self.assertEqual(self.w("cargo build", 8, 0), 1)            # queue off

    def test_heavy_weighs_what_it_runs(self):
        argv = ["python3", "-I", "/x/sharedbox-heavy-run", "8G", "/bin/bash", "-c", 'exec "$@"', "heavy"]
        what = q.classify(argv, {"TREEHOUSE_CHECKQ": "job"})
        self.assertEqual(q.weight(argv + ["cargo", "build"], what, 8, 4), 2)
        self.assertEqual(q.weight(argv + ["python3", "x.py"], what, 8, 4), 1)

    def test_wide_checks_take_more(self):
        Q = q.Queue(4)
        self.assertEqual(Q.add(1, 1000, "cargo build", 0, 2), "run")
        self.assertEqual(Q.add(2, 1000, "cargo build", 0, 2), "run")
        self.assertEqual(Q.add(3, 1000, "tsc", 0, 1), "wait")
        self.assertEqual(Q.gone(1, 5), [3])

    def test_no_narrow_check_passes_a_wide_one(self):
        Q = q.Queue(4)
        for p in (1, 2, 3):
            Q.add(p, 1000, "tsc", 0)
        self.assertEqual(Q.add(4, 1000, "cargo build", 1, 2), "wait")
        self.assertEqual(Q.add(5, 1000, "tsc", 2, 1), "wait")
        self.assertEqual(Q.gone(1, 5), [4])
        self.assertEqual(Q.gone(2, 6), [5])

    def test_nix_builds_and_vms_take_slots_but_never_all(self):
        Q = q.Queue(4)
        Q.others = 40                                            # a VM test run using the whole machine
        self.assertEqual(Q.used(0), 2)
        self.assertEqual([Q.add(p, 1000, "tsc", 0) for p in (1, 2, 3)], ["run", "run", "wait"])
        self.assertTrue(q.queue_full(dict(Q.snapshot(0), ts=90), 100))
        Q.others = 0
        self.assertEqual(Q.admit(1), [3])

    def test_one_check_always_goes_on(self):
        Q = q.Queue(2)
        Q.others = 9
        self.assertEqual(Q.add(1, 1000, "cargo build", 0, 2), "run")

    def test_meter(self):
        m = q.Meter()
        self.assertEqual(m.cores(0, {"nix": 10.0}), 0)           # first look: nothing to compare with
        self.assertEqual(m.cores(5, {"nix": 30.0, 77: 1.0}), 4)
        self.assertEqual(m.cores(10, {"nix": None, 77: 6.0}), 1)

    def test_cgroups_and_vm_time(self):
        with tempfile.TemporaryDirectory() as d:
            for rel in ("system.slice/nix-daemon.service", "heavy.slice/docker-ab.scope",
                        "user.slice/user-1000.slice/user@1000.service/heavy.slice/docker-cd.scope"):
                os.makedirs(os.path.join(d, rel))
                with open(os.path.join(d, rel, "cpu.stat"), "w") as f:
                    f.write("usage_usec 2500000\nuser_usec 1\n")
            self.assertEqual([q.cores_used(c) for c in q.job_cgroups(d)], [2.5] * 3)
            os.makedirs(f"{d}/9")
            with open(f"{d}/9/stat", "w") as f:
                f.write("9 (qemu (x) y) S 1 " + "0 " * 9 + "250 50 0 0\n")
            self.assertEqual(q.pid_cpu(9, d), 3.0)
            self.assertIsNone(q.pid_cpu(10, d))


class ProcReaders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proc = self.tmp.name
        os.makedirs(f"{self.proc}/42")
        with open(f"{self.proc}/42/cmdline", "wb") as f:
            f.write(b"node\0/x/node_modules/.bin/vitest\0run\0")
        with open(f"{self.proc}/42/environ", "wb") as f:
            f.write(b"PATH=/bin\0TREEHOUSE_CHECKQ=job\0SECRET=x\0")
        with open(f"{self.proc}/42/status", "w") as f:
            f.write("Name:\tnode\nState:\tT (stopped)\nPPid:\t7\nUid:\t1002\t1002\t1002\t1002\n"
                    "SigPnd:\t0000000000000000\nShdPnd:\t0000000000004000\n")
        with open(f"{self.proc}/42/cgroup", "w") as f:
            f.write("0::/user.slice/user-1002.slice/user@1002.service/app.slice/x.scope\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_foreground_requires_a_login_scope_and_the_terminal(self):
        def context(group=8, tty=34, scope="session-3.scope"):
            with open(f"{self.proc}/42/stat", "w") as f:
                f.write(f"42 (a) b) R 1 8 8 {tty} {group} " + "0 " * 13 + "1000")
            with open(f"{self.proc}/42/cgroup", "w") as f:
                f.write(f"0::/user.slice/user-1002.slice/{scope}\n")
            return q.session(42, 1002, self.proc)
        self.assertEqual(context(), (1000, True))
        self.assertEqual(context(group=9), (1000, False))
        self.assertEqual(context(tty=0), (1000, False))
        self.assertEqual(context(scope="user@1002.service/session-3.scope"), (1000, False))
        self.assertEqual(q.session(99, 1002, self.proc), (None, False))

    def test_readers(self):
        self.assertEqual(q.read_argv(42, self.proc), ["node", "/x/node_modules/.bin/vitest", "run"])
        self.assertEqual(q.read_env(42, proc=self.proc), {"TREEHOUSE_CHECKQ": "job"})
        st = q.read_status(42, self.proc)
        self.assertEqual((st["uid"], st["ppid"], st["state"]), (1002, 7, "T"))
        self.assertTrue(q.wants_to_die(st["pending"]))           # bit 15 = SIGTERM
        self.assertFalse(q.wants_to_die(1 << 16))                # SIGSTKFLT: not a stop request
        self.assertFalse(q.in_container(42, self.proc))
        self.assertIsNone(q.read_argv(99, self.proc))



class DaemonResume(unittest.TestCase):
    def daemon(self):
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "sharedbox-checkq")
        loader = importlib.machinery.SourceFileLoader("sbcheckqd_t", path)
        d = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(d)
        return d, d.Daemon.__new__(d.Daemon)

    def test_default_and_machine_settings(self):
        d, _ = self.daemon()
        with mock.patch.object(d, "nix_builders", return_value=set()):
            for cfg, want in (({}, "report"), ({"CHECK_FAIR": "off"}, "off"), ({"CHECK_FAIR": "on"}, "on")):
                with mock.patch.object(d.sb, "load_config", return_value={**d.sb.DEFAULTS, **cfg}):
                    self.assertEqual(d.Daemon().queue.mode, want)

    def test_live_exec_in_an_old_process_matches_original_admissions(self):
        # A launcher can spend seconds preparing before it becomes the check, keeping its PID.
        d, daemon = self.daemon()
        daemon.observe, daemon.only_test = False, False
        daemon.builders, daemon.ncpu, daemon.hz = set(), 4, 100
        daemon.peers_line, daemon.peers_at = "", 0

        def status(pid):
            return {"uid": 1002 if pid == 4 else 1001, "ppid": 1}

        for mode in ("report", "off", "on"):
            with self.subTest(mode=mode), mock.patch.object(q, "read_status", side_effect=status), \
                    mock.patch.object(q, "read_env", return_value={}), mock.patch.object(d, "log"), \
                    mock.patch.object(q, "read_argv", return_value=["pytest"]), mock.patch.object(d, "tell"), \
                    mock.patch.object(q, "in_container", return_value=False), mock.patch.object(daemon, "write_state"), \
                    mock.patch.object(q, "session", return_value=(700, False)), mock.patch.object(d.os, "kill") as kill, \
                    mock.patch.object(d.time, "clock_gettime", return_value=10):
                daemon.queue = q.Queue(2, mode=mode)
                for pid in range(1, 5):
                    daemon.on_exec(pid, 10)
                self.assertEqual(list(daemon.queue.running), [1, 2])
                self.assertEqual(list(daemon.queue.waiting), [3, 4])
                daemon.on_exit(1, 11)
                daemon.on_exit(2, 12)
                # The original daemon stops the overflow, then resumes the less busy account first.
                self.assertEqual(kill.call_args_list, [mock.call(3, d.signal.SIGSTOP), mock.call(4, d.signal.SIGSTOP),
                                                      mock.call(4, d.signal.SIGCONT), mock.call(3, d.signal.SIGCONT)])

    def test_new_launch_only_and_descendants_share_one_charge(self):
        d, daemon = self.daemon()
        daemon.queue = q.Queue(1, mode="on")
        daemon.queue.add(1, 1001, "check", 0)
        daemon.observe, daemon.only_test = False, False
        daemon.builders, daemon.ncpu, daemon.hz = set(), 4, 100
        daemon.peers_line, daemon.peers_at = "", 0
        env = {"TREEHOUSE_PRIORITY": "urgent", "TREEHOUSE_FREES": "999", "INTERACTIVE": "1"}

        def status(pid):
            return {"uid": 1001, "ppid": 2 if pid == 3 else 1, "pending": 0}
        with mock.patch.object(q, "read_status", side_effect=status), mock.patch.object(q, "read_env", return_value=env), \
                mock.patch.object(q, "read_argv", return_value=["pytest"]) as argv, \
                mock.patch.object(q, "in_container", return_value=False), mock.patch.object(d, "log"), \
                mock.patch.object(q, "session", return_value=(999, False)) as session, \
                mock.patch.object(d.time, "clock_gettime", return_value=10), mock.patch.object(d.os, "kill") as kill, \
                mock.patch.object(daemon, "write_state"), mock.patch.object(d, "tell") as tell:
            daemon.on_exec(2, 10)
            self.assertIn("slots", tell.call_args.args[1])
            self.assertFalse(daemon.queue.waiting[2]["interactive"])
            self.assertEqual(daemon.queue.waiting[2]["frees"], q.fair.MAX_FREES)
            daemon.on_exec(3, 10)
            self.assertFalse(daemon.queue.tracked(3))
            session.return_value = (1, False)
            with mock.patch.object(d.os, "listdir", return_value=["4"]):
                daemon.scan(10)  # missed a long-running job
            self.assertIn(4, daemon.queue.running)
            session.return_value = (999, False)
            argv.return_value = ["systemd-run"]
            env["TREEHOUSE_CHECKQ"] = "job:5"
            daemon.on_exec(5, 10)
            self.assertFalse(daemon.queue.tracked(5))       # systemd-run is left alone, what it becomes is the check
            kill.assert_called_once_with(2, d.signal.SIGSTOP)
            session.return_value = (1, False)               # found late: only safe to pause while it still waits for its turn
            argv.return_value = ["python3", "-I", "/x/sharedbox-heavy-run", "7G", "pytest"]
            for pid, waits in ((5, True), (6, False)):
                env["TREEHOUSE_CHECKQ"] = f"job:{pid}"
                with mock.patch.object(q, "before_turn", return_value=waits), \
                        mock.patch.object(d.os, "listdir", return_value=[str(pid)]):
                    daemon.scan(10)
                self.assertEqual(pid in daemon.queue.waiting, waits)
            daemon.queue.waiting.pop(5)
            daemon.release_all()
            self.assertEqual(kill.call_args.args, (2, d.signal.SIGCONT))

    def test_private_turn_and_public_summary(self):
        d, _ = self.daemon()
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(d, "nix_builders", return_value=set()), \
                mock.patch.object(q, "STATE", tmp + "/state"), mock.patch.object(d, "STATE", tmp + "/state"), \
                mock.patch.object(d.os, "fchown") as owner, mock.patch.object(d, "log") as log:
            daemon = d.Daemon()
            queue = daemon.queue
            queue.slots = 1
            queue.add(40, uid, "private", 0)
            queue.add(41, uid, "private", 1)
            queue.add(42, uid + 1, "another", 2, interactive=True)
            daemon.write_state(3)
            self.assertEqual(q.my_state()["running"], [{"pid": 40}])
            self.assertEqual([r["pid"] for r in q.my_state()["waiting"]], [41])
            self.assertTrue(q.wait_turn(40))
            self.assertEqual(owner.call_args.args[1:], (uid + 1, -1))
            self.assertEqual(os.stat(q.STATE).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(f"{q.STATE}.users/{uid}").st_mode & 0o777, 0o400)
            self.assertEqual(q.read_state()["waiting"], 2)
            self.assertEqual(q.checks_summary(q.read_state()), {"slots": 1, "holding": 1, "waiting": 2})
            self.assertEqual(queue.gone(40, 4), [41])
            daemon.write_state(4)
            public = q.read_state()
            self.assertIn("change 1 of 1", q.summary(public, time.time()))
            self.assertIn("foreground", str(log.call_args))
            with mock.patch("builtins.print") as output:
                self.assertEqual(q.main(["summary", "--json"]), 0)
                self.assertIn('"mine": []', output.call_args.args[0])
                self.assertNotIn('"pid"', output.call_args.args[0])
            for value in ("private", "another", "what", "uid", "pid"):
                self.assertNotIn(value, str(public))
                self.assertNotIn(value, str(log.call_args))
            self.assertNotIn("private", str(q.read_state(q.STATE)))
            queue.gone(41, 5)
            daemon.write_state(5)
            self.assertFalse(os.path.exists(f"{q.STATE}.users/{uid}"))

    def test_recovery_accepts_legacy_state_and_checks_new_start_times(self):
        d, daemon = self.daemon()
        snap = {"waiting": [{"pid": 3, "uid": 1000}, {"pid": 4, "uid": 1000, "born": 99},
                            {"pid": 5, "uid": 1000, "born": 42}, {"pid": 6, "uid": 1001}]}
        with mock.patch.object(q, "read_state", return_value=snap), mock.patch.object(d, "log"), \
                mock.patch.object(q, "read_status", return_value={"state": "T", "uid": 1000}), \
                mock.patch.object(q, "session", return_value=(42, False)), mock.patch.object(d.os, "kill") as kill:
            daemon.recover()
        self.assertEqual(kill.call_args_list, [mock.call(p, d.signal.SIGCONT) for p in (3, 5)])

    def test_tick_releases_a_cancelled_check_immediately(self):
        d, daemon = self.daemon()
        daemon.queue = q.Queue(1, mode="on")
        daemon.queue.add(10, 1, "batch", 0)
        daemon.queue.add(11, 1, "batch", 1)
        daemon.wrote = daemon.measured = 1
        with mock.patch.object(d.os, "kill") as kill, mock.patch.object(d.os.path, "exists", return_value=True), \
                mock.patch.object(d, "log"), mock.patch.object(daemon, "write_state") as write, \
                mock.patch.object(q, "read_status", return_value={"pending": 1 << (d.signal.SIGTERM - 1)}):
            daemon.tick(2)
        kill.assert_called_once_with(11, d.signal.SIGCONT)
        write.assert_called_once_with(2)
        self.assertFalse(daemon.queue.waiting)

    def test_vanished_waiter_can_admit_the_new_arrival_during_resume(self):
        d, daemon = self.daemon()
        daemon.queue = q.Queue(1, hold_max_s=5, mode="on")
        daemon.queue.add(1, 1000, "check", 0)
        daemon.queue.add(2, 1000, "check", 1, interactive=True)
        daemon.observe, daemon.only_test = False, False
        daemon.builders, daemon.ncpu, daemon.hz = set(), 4, 100
        with mock.patch.object(q, "read_status", return_value={"uid": 1001, "ppid": 1}), \
                mock.patch.object(q, "read_argv", return_value=["pytest"]), mock.patch.object(q, "read_env", return_value={}), \
                mock.patch.object(q, "in_container", return_value=False), mock.patch.object(q, "session", return_value=(999, True)), \
                mock.patch.object(d.time, "clock_gettime", return_value=10), mock.patch.object(daemon, "write_state") as write, \
                mock.patch.object(d.os, "kill", side_effect=[ProcessLookupError, None]) as kill, \
                mock.patch.object(d, "tell"), mock.patch.object(d, "log"):
            daemon.on_exec(3, 10)
        self.assertEqual(kill.call_args_list, [mock.call(2, d.signal.SIGCONT), mock.call(3, d.signal.SIGCONT)])
        self.assertEqual(daemon.queue.counted(10), [3])
        self.assertFalse(daemon.queue.waiting)
        write.assert_called_once_with(10)

    def test_shutdown_between_grant_and_continue_finishes_the_round(self):
        d, daemon = self.daemon()
        daemon.observe = daemon.only_test = False
        daemon.queue = q.Queue(1)
        for pid in (1, 2, 3):
            daemon.queue.add(pid, 1000, "check", 0)
        gone = daemon.queue.gone

        def stop_after_grant(pid, now):
            admitted = gone(pid, now)
            self.assertEqual(admitted, [2])
            install.call_args.args[1](d.signal.SIGTERM, None)
            return admitted

        with mock.patch.object(daemon, "recover"), mock.patch.object(daemon, "write_state"), \
                mock.patch.object(d.sb, "boxes", return_value={}), mock.patch.object(d, "connector"), \
                mock.patch.object(d.signal, "signal") as install, mock.patch.object(d.os, "kill") as kill, \
                mock.patch.object(d, "events", return_value=[("exit", 1)]), mock.patch.object(d, "log"), \
                mock.patch.object(d.select, "select", side_effect=[([1], [], [])]), mock.patch.object(d, "tell"), \
                mock.patch.object(d.time, "monotonic", return_value=1), mock.patch.object(daemon, "tick"), \
                mock.patch.object(daemon.queue, "gone", side_effect=stop_after_grant):
            daemon.run()
        self.assertEqual(install.call_args.args[0], d.signal.SIGTERM)
        self.assertEqual(kill.call_args_list, [mock.call(2, d.signal.SIGCONT), mock.call(3, d.signal.SIGCONT)])
        self.assertFalse(daemon.queue.waiting)

    def test_a_slot_freed_by_a_vanished_process_continues_the_next_one(self):
        """gone() admits waiters (still stopped): the daemon must continue them, or a check hangs for good."""
        from unittest import mock
        d, daemon = self.daemon()
        daemon.queue = q.Queue(1)
        daemon.queue.add(1, 1000, "vitest", 0)
        daemon.queue.add(2, 1000, "tsc", 1)
        daemon.queue.add(3, 2000, "pytest", 2)
        sent = []

        def kill(pid, sig):
            if pid == 2:
                raise ProcessLookupError   # gone between being admitted and continued
            sent.append(pid)
        with mock.patch.object(d.os, "kill", kill), mock.patch.object(d, "tell", lambda *a: None), \
                mock.patch.object(d, "log", lambda *a: None):
            daemon.resume(daemon.queue.gone(1, 10), 10)
        self.assertEqual(sent, [3])
        self.assertIn(3, daemon.queue.running)

    def test_tick_continues_the_waiter_a_missed_exit_lets_in(self):
        """Polling mode (or dropped exit events): tick() finds the dead check; the waiter it admits is continued."""
        from unittest import mock
        d, daemon = self.daemon()
        daemon.queue = q.Queue(1)
        daemon.queue.add(1, 1000, "vitest", 0)
        daemon.queue.add(2, 2000, "pytest", 1)
        daemon.wrote = daemon.measured = 10
        daemon.write_state = mock.Mock()
        sent = []
        with mock.patch.object(d.os, "kill", lambda pid, sig: sent.append((pid, sig))), \
                mock.patch.object(d.os.path, "exists", lambda p: p != "/proc/1"), \
                mock.patch.object(d.q, "read_status", lambda pid: None), \
                mock.patch.object(d, "tell", lambda *a: None), mock.patch.object(d, "log", lambda *a: None):
            daemon.tick(10)
        self.assertEqual(sent, [(2, d.signal.SIGCONT)])
        self.assertEqual(list(daemon.queue.running), [2])

if __name__ == "__main__":
    unittest.main()


class Moving(unittest.TestCase):
    def test_kind(self):
        cases = {"npm test": "test", "pnpm run typecheck": "pure", "pnpm lint --fix": None, "npx tsc --noEmit": "pure",
                 "npx -y tsc -b": None, "npx eslint .": "pure", "npx eslint --fix .": None, "cargo clippy": "pure",
                 "cargo build": None, "pytest -x": "test", "npm run build": None, "bunx vitest run": "test",
                 "python3 train.py": None, "pnpm exec vitest run": "test", "go vet ./...": "pure", "": None}
        for line, want in cases.items():
            self.assertEqual(q.kind(line.split()), want, line)

    def test_queue_full(self):
        self.assertFalse(q.queue_full(None, 100))
        self.assertFalse(q.queue_full({"ts": 10, "slots": 2, "holding": 2, "waiting": []}, 100))   # stale
        self.assertTrue(q.queue_full({"ts": 90, "slots": 2, "holding": 2, "waiting": []}, 100))
        self.assertTrue(q.queue_full({"ts": 90, "slots": 2, "holding": 1, "waiting": [{}]}, 100))
        self.assertFalse(q.queue_full({"ts": 90, "slots": 2, "holding": 1, "waiting": []}, 100))
        self.assertEqual(q.checks_summary({"ts": 90, "slots": 4, "holding": 3, "waiting": [{}, {}]}, 100),
                         {"slots": 4, "holding": 3, "waiting": 2})
        self.assertIsNone(q.checks_summary({"ts": 10, "slots": 4}, 100))

    def test_overflow_requires_healthy_recent_room_and_a_faster_copy(self):
        import sbmulti
        argv = ["cargo", "check"]
        local = {"name": "birchbox", "ok": True, "score": 0}
        peer = {"name": "oakbox", "ok": True, "score": 6}
        def best(data, ok=True, seconds=4):
            return q.overflow_peer(argv, [local, dict(peer, ok=ok, data=data)], "birchbox", {"oakbox": seconds}, 5)
        good = {"ncpu": 12, "checks": {"slots": 6, "holding": 3, "waiting": 0}}
        self.assertEqual(best(good), "oakbox")
        self.assertFalse(best(good, ok=False))
        self.assertFalse(best(None))
        self.assertFalse(best(good, seconds=5))
        self.assertFalse(best(dict(good, maintenance=True)))
        self.assertFalse(best(dict(good, checks=dict(good["checks"], holding=4))))
        self.assertFalse(best(dict(good, checks=dict(good["checks"], waiting=1))))
        for ts in (1, 101):
            stale = q.checks_summary({"ts": ts, "slots": 8}, 100)
            self.assertFalse(best(sbmulti.clean_box(dict(good, v=1, checks=stale))))

    def test_overflow_before_a_wide_job_and_legacy_fallback(self):
        import sbroute
        queue = q.Queue(4, mode="on")
        for pid in range(3):
            queue.add(pid, 1, "check", 0)
        self.assertEqual(queue.next_free(2), 0)
        queue.gone(0, 30)
        queue.gone(1, 30)
        queue.gone(2, 30)
        for pid in range(3):
            queue.add(pid, 1, "check", 31)
        snap = dict(queue.snapshot(32), ts=100)
        self.assertEqual(snap["next_s"], 29)
        rows = [{"name": "birchbox", "score": 1, "ok": True}, {"name": "oakbox", "ok": True, "score": 4,
                 "data": {"ncpu": 4, "checks": {"slots": 2, "holding": 1, "waiting": 0}}}]
        rec = {"machines": {"oakbox": {"at": 99, "s": 10, "clean": True, "around": []}}, "here": [15]}
        with mock.patch.dict(os.environ, TREEHOUSE_ROUTE="auto"), mock.patch.object(os, "cpu_count", return_value=8), \
                mock.patch.object(sbroute, "Job") as job, mock.patch.object(sbroute, "Memory") as mem, \
                mock.patch.object(sbroute, "surroundings", return_value=[]), mock.patch.object(time, "time", return_value=101), \
                mock.patch.object(sbroute, "rooms", return_value=(rows, "birchbox")):
            job.return_value.kind = "pure"
            job.return_value.stay.return_value = ""
            mem.return_value.command.return_value = rec
            self.assertEqual(q.overflow(["cargo", "check"], snap, 100), "oakbox")
            self.assertFalse(q.overflow(["cargo", "build"], snap, 100))
            self.assertEqual(q.overflow(["cargo", "check"], dict(snap, holding=4, mode="report"), 100), "--anywhere")
            self.assertFalse(q.overflow(["cargo", "check"], dict(snap, next_s=10), 100))

    def test_score_and_prep(self):
        import sbmulti
        base = {"ncpu": 8, "load1": 1.0, "level": "calm", "mem": 40, "disk_free": 50}
        self.assertEqual(sbmulti.score(base), 7.0)
        self.assertEqual(sbmulti.score({**base, "checks": {"slots": 4, "holding": 4, "waiting": 0}}), 0.0)
        self.assertEqual(sbmulti.score({**base, "checks": {"slots": 4, "holding": 2, "waiting": 1}}), 2.0)
        self.assertEqual(sbmulti.score({**base, "checks": None}), 7.0)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(sbmulti.auto_prep(d), "")
            open(os.path.join(d, "package-lock.json"), "w").close()
            self.assertIn("npm ci", sbmulti.auto_prep(d))
            open(os.path.join(d, "pnpm-lock.yaml"), "w").close()
            self.assertIn("pnpm install --frozen-lockfile", sbmulti.auto_prep(d))
