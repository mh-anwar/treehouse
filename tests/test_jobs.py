"""Heavy jobs: the `docker` wrapper (job containers take turns and get a memory ceiling, services untouched), `heavy`,
agent-guard's name list, the sizing helpers and `sharedbox-tune` setup (links, the hand-installed version's limit
kept, its leftovers removed). A fake docker records the arguments; no Docker, no root.
    python3 -m unittest tests.test_jobs -v"""

import importlib.machinery
import importlib.util
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
BIN = os.path.join(ROOT, "bin")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)

sys.path.insert(0, LIB)
import sbcommon as sb  # noqa: E402

FAKE = """#!/bin/sh
case "$1" in
  inspect) echo false ;;
  ps) ;;
  *) printf '%s\\n' "$@" > "$OUT" ;;
esac
"""


def rd(path):
    with open(path) as f:
        return f.read()


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


class Wrapper(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.d = work.name
        self.fake = os.path.join(self.d, "docker")
        with open(self.fake, "w") as f:
            f.write(FAKE)
        os.chmod(self.fake, 0o755)
        self.out = os.path.join(self.d, "args")
        self.cg = os.path.join(self.d, "cg")
        os.makedirs(os.path.join(self.cg, "heavy.slice"))
        self.conf = os.path.join(self.d, "sharedbox.conf")
        with open(self.conf, "w") as f:
            f.write("DOCKER_JOB_SLOTS=2\nDOCKER_JOB_MEM=4g\n")
        self.lock = os.path.join(self.d, "lock")
        open(self.lock, "w").close()
        self.env = dict(os.environ, TREEHOUSE_REAL_DOCKER=self.fake, OUT=self.out, TREEHOUSE_CONF=self.conf,
                        TREEHOUSE_CGROUP_ROOT=self.cg, TREEHOUSE_DOCKER_LOCK=self.lock, TMPDIR=self.d)
        for k in ("BOXCAP_OFF", "TREEHOUSE_DOCKER_JOBS", "DOCKER_HOST", "TREEHOUSE_DOCKER_SLOTS",
                  "BOXCAP_EXPRESS", "TREEHOUSE_DOCKER_EXPRESS"):
            self.env.pop(k, None)

    def run_docker(self, *args, env=None, **kw):
        return subprocess.run([os.path.join(BIN, "sharedbox-docker"), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=20, **kw)

    def got(self):
        with open(self.out) as f:
            return f.read().splitlines()

    def test_services_and_other_commands_untouched(self):
        for args in (["run", "-d", "--name", "db", "postgres"], ["run", "-d", "--restart", "unless-stopped", "redis"],
                     ["run", "--restart=always", "x"], ["ps", "-a"], ["compose", "up", "-d"], ["build", "."]):
            if os.path.exists(self.out):
                os.unlink(self.out)
            self.run_docker(*args)
            if args[0] == "ps":
                continue
            self.assertEqual(self.got(), args, args)

    def test_job_gets_limits(self):
        r = self.run_docker("run", "--rm", "alpine", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        a = self.got()
        self.assertEqual(a[0], "run")
        for flag, val in (("--memory", "4g"), ("--memory-swap", "4g"), ("--cgroup-parent", "heavy.slice"),
                          ("--oom-score-adj", "900"), ("--ulimit", "core=0:0")):
            self.assertEqual(a[a.index(flag) + 1], val, flag)
        self.assertEqual(a[-2:], ["alpine", "true"])

    def test_callers_flags_win_but_memory_is_capped(self):
        # An unrelated limit must not enable crash dumps. Both core flag forms override the default.
        self.run_docker("create", "--ulimit", "nofile=512", "alpine")
        self.assertIn("core=0:0", self.got())
        for flags in (("--ulimit", "core=4096"), ("--ulimit=core=-1:-1",)):
            self.run_docker("run", "--rm", *flags, "alpine")
            self.assertNotIn("core=0:0", self.got())
            self.assertIn(flags[-1], self.got())
        self.run_docker("run", "--rm", "--oom-score-adj", "100", "-m", "2g", "alpine")
        a = self.got()
        self.assertEqual(a.count("--oom-score-adj"), 1)
        self.assertEqual(a[a.index("-m") + 1], "2g")
        r = self.run_docker("run", "--rm", "--memory=64g", "alpine")
        self.assertIn("using 4g", r.stderr)
        a = self.got()
        self.assertIn("--memory=4g", a)
        self.assertNotIn("--memory=64g", a)

    def test_waits_for_a_slot_machine_wide(self):
        mine = os.path.join(self.cg, "heavy.slice", "docker-aaa.scope")
        theirs = os.path.join(self.cg, "user.slice", "user-1001.slice", "user@1001.service", "heavy.slice",
                              "docker-bbb.scope")
        os.makedirs(mine)
        os.makedirs(theirs)
        p = subprocess.Popen([os.path.join(BIN, "sharedbox-docker"), "run", "--rm", "alpine"], env=self.env,
                             stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        self.assertIsNone(p.poll(), "should wait: 2 of 2 slots taken")
        self.assertFalse(os.path.exists(self.out))
        os.rmdir(theirs)
        p.wait(timeout=20)
        self.assertIn("waiting", p.stderr.read())
        p.stderr.close()
        self.assertTrue(os.path.exists(self.out))

    def test_chat_disk_stalls_only_defer_overlapping_jobs_and_release_the_lock(self):
        app = os.path.join(self.cg, "user.slice", "user-1001.slice", "user@1001.service", "app.slice")
        t3 = os.path.join(app, "sb-t3.service")
        waits = os.path.join(self.d, "waits")
        sleeper = os.path.join(self.d, "sleep")
        # A detached job records its arguments before the wrapper's final handoff sleep.
        # Only record admission waits, while another caller should be able to take the lock.
        with open(sleeper, "w") as f:
            f.write("""#!/bin/sh
[ ! -e "$OUT" ] || exit 0
flock -n "$TREEHOUSE_DOCKER_LOCK" true || echo locked >> "$WAITS"
echo "$1" >> "$WAITS"
[ -z "$RELIEVE" ] || rm -f "$RELIEVE"
""")
        os.chmod(sleeper, 0o755)

        def admission(full, *args, service=t3, relieve=False, **overrides):
            os.makedirs(service, exist_ok=True)
            pressure = os.path.join(service, "io.pressure")
            with open(pressure, "w") as f:
                f.write(f"some avg10=98.00 avg60=99.00\nfull avg10={full} avg60=55.00\n")
            for path in (self.out, waits):
                if os.path.exists(path):
                    os.unlink(path)
            env = dict(self.env, PATH=self.d + os.pathsep + self.env["PATH"], WAITS=waits,
                       RELIEVE=pressure if relieve else "", **overrides)
            result = self.run_docker("run", "-d", *args, "image", env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.got()[-1], "image")
            if not os.path.exists(waits):
                return []
            self.assertIn("waiting", result.stderr)
            self.assertNotIn("locked", rd(waits))
            return [float(n) for n in rd(waits).splitlines()]

        self.assertFalse(admission("10.00", "--rm"))  # first job
        os.makedirs(os.path.join(self.cg, "heavy.slice", "docker-a.scope"))
        self.assertFalse(admission("10.00"))  # long-lived service
        self.assertFalse(admission("10.00", "--rm", TREEHOUSE_DOCKER_EXPRESS="1"))
        for reading in ("9.99", "unknown", "200.00"):
            self.assertFalse(admission(reading, "--rm"))
        # T3 alone misses hosts that have already moved to Dream.
        for service in (t3, os.path.join(app, "sb-dream-code.service"),
                        os.path.join(self.cg, "system.slice", "treehouse-dream.service")):
            with self.subTest(service=service):
                short = admission("10.00", "--rm", service=service, relieve=True)
                self.assertEqual(len(short), 1)
                self.assertGreater(short[0], 0)
        persistent = admission("100.00", "--rm")
        self.assertGreater(sum(persistent), sum(short))
        self.assertLessEqual(sum(persistent), 12)

    def test_no_limit_and_bypass(self):
        os.makedirs(os.path.join(self.cg, "heavy.slice", "docker-a.scope"))
        os.makedirs(os.path.join(self.cg, "heavy.slice", "docker-b.scope"))
        env = dict(self.env, TREEHOUSE_DOCKER_SLOTS="0")
        self.assertEqual(self.run_docker("run", "--rm", "alpine", env=env).returncode, 0)
        self.assertIn("--memory", self.got())
        env = dict(self.env, BOXCAP_OFF="1")
        self.run_docker("run", "--rm", "alpine", env=env)
        self.assertEqual(self.got(), ["run", "--rm", "alpine"])

    def test_express_lane(self):
        os.makedirs(os.path.join(self.cg, "heavy.slice", "docker-a.scope"))
        os.makedirs(os.path.join(self.cg, "heavy.slice", "docker-b.scope"))
        env = dict(self.env, TREEHOUSE_DOCKER_EXPRESS="1")
        self.assertEqual(self.run_docker("run", "--rm", "alpine", env=env).returncode, 0)

    def test_docker_resolution_during_an_upgrade(self):
        # A second wrapper can acquire the same slot lock twice. The old
        # host-dependent "ps" check passed even if Docker exited in error.
        wrapper = os.path.join(self.d, "wrapper")
        source = rd(os.path.join(BIN, "sharedbox-docker"))
        with open(wrapper, "w") as f:
            f.write(re.sub(r"(/run/current-system/sw|/usr)?/bin/docker", lambda m: self.d + m[0], source))
        env = self.env.copy()
        env.pop("TREEHOUSE_REAL_DOCKER")
        old = self.d + "/usr/bin/docker"
        native = self.d + "/run/current-system/sw/bin/docker"
        os.makedirs(os.path.dirname(old))
        os.makedirs(os.path.dirname(native))
        os.symlink(self.fake, native)
        with open(old, "w") as f:
            f.write("#!/bin/sh\nexit 88\n")
        os.chmod(old, 0o755)
        subprocess.run(["bash", wrapper, "--version"], env=env, check=True, timeout=5)
        self.assertEqual(self.got(), ["--version"])
        os.unlink(native)
        os.unlink(old)
        os.chmod(wrapper, 0o755)
        os.symlink(wrapper, old)
        r = subprocess.run(["bash", wrapper, "--version"], env=env, capture_output=True, timeout=5)
        self.assertEqual(r.returncode, 127)

    def test_auto_sizes_match_python(self):
        with open(self.conf, "w") as f:
            f.write("DOCKER_JOB_SLOTS=auto\n")
        self.run_docker("run", "--rm", "alpine")
        a = self.got()
        self.assertEqual(a[a.index("--memory") + 1], sb.docker_job_mem({}))


class Heavy(unittest.TestCase):
    def test_disk_priority_only_applies_to_local_jobs_and_preserves_memory_scope(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            for name, body in {
                "ionice": """echo "ionice $*" >> "$LOG"
if [ "$1" = -p ]; then echo "$POLICY"; exit 0; fi
exit "$RESULT"
""",
                "systemd-run": """echo "scope $*" >> "$LOG"
case "$*" in *IOAccounting=yes*) [ "$POLICY" != unsupported ] || exit 1;; esac
while [ "$#" -gt 0 ] && [ "$1" != -- ]; do shift; done
shift
exec "$@"
""",
            }.items():
                path = os.path.join(d, name)
                with open(path, "w") as f:
                    f.write("#!/bin/sh\n" + body)
                os.chmod(path, 0o755)
            wrapper = os.path.join(BIN, "sharedbox-heavy")
            env = dict(os.environ, PATH=d + ":" + os.environ["PATH"], LOG=log, SHAREDBOX_LIB=d,
                       TREEHOUSE_HEAVY_HERE="1", TREEHOUSE_CHECKQ="off", TREEHOUSE_HEAVY_PLAIN="")
            subprocess.run([wrapper, "--help"], env=env, capture_output=True, check=True, timeout=10)
            self.assertFalse(os.path.exists(log))
            for plain, policy, result in (("", "none: prio 0", "0"), ("", "unsupported", "0"),
                                          ("1", "best-effort: prio 4", "1"),
                                          ("1", "idle", "0"), ("1", "", "0")):
                with self.subTest(plain=plain, policy=policy):
                    process = subprocess.run([wrapper, "-m", "3G", "-w", "45", "--", "sh", "-c",
                                              'echo "$$"; exit 7'], env=dict(env, TREEHOUSE_HEAVY_PLAIN=plain,
                                              POLICY=policy, RESULT=result), capture_output=True, text=True, timeout=10)
                    self.assertEqual((process.returncode, process.stderr), (7, ""))
                    pid = process.stdout.strip()
                    lines = rd(log).splitlines()
                    os.unlink(log)
                    self.assertEqual(lines[0], f"ionice -p {pid}")
                    changes = [line for line in lines if line.startswith("ionice -c")]
                    self.assertEqual(changes, [] if policy in ("idle", "", "unsupported") else [f"ionice -c 2 -n 7 -p {pid}"])
                    scopes = [line for line in lines if line.startswith("scope ")]
                    # On older managers only the harmless probe may fail. The job still
                    # runs once with its own CPU and memory controls.
                    expected = [] if plain else ([True, False, False] if policy == "unsupported" else [True, True])
                    self.assertEqual(["IOAccounting=yes" in scope for scope in scopes], expected)
                    if scopes:
                        # Check the actual invocation, including the retry without accounting.
                        self.assertIn("--expand-environment=no", scopes[-1].split(" -- ", 1)[0].split())
                        self.assertIn('echo "$$"; exit 7', scopes[-1])
                    for scope in scopes:
                        self.assertIn("--slice=heavy.slice", scope)
                        self.assertIn("MemoryMax=3G", scope)
                        self.assertIn("CPUWeight=45", scope)

    def test_heavy_slices_favor_foreground_io_without_a_rate_limit(self):
        system = rd(os.path.join(ROOT, "systemd", "heavy.slice"))
        user = rd(os.path.join(ROOT, "nix", "parts", "memory.nix")).split("systemd.user.slices.heavy", 1)[1]
        self.assertIn("IOWeight=20", system)
        self.assertIn("IOWeight = lib.mkDefault 20", user)
        self.assertIn('Delegate = lib.mkDefault "pids memory cpu io"', user)
        for unit in (system, user):
            self.assertRegex(unit, r'MemoryHigh\s*=\s*"?60%')
            self.assertRegex(unit, r'MemoryMax\s*=\s*"?75%')
            self.assertNotRegex(unit, r"IO(Read|Write)(Bandwidth|IOPS)Max")

    def test_runs_command_and_keeps_exit_code(self):
        # only the wrapper itself: never this machine's real check queue (a full queue paused it, and the nightly
        # update's test run then failed) nor its installed lib
        env = dict(os.environ, TREEHOUSE_HEAVY_PLAIN="1", TREEHOUSE_CHECKQ="off", TREEHOUSE_HEAVY_HERE="1",
                   SHAREDBOX_LIB=os.path.join(os.path.dirname(BIN), "lib"))
        r = subprocess.run([os.path.join(BIN, "sharedbox-heavy"), "--", "sh", "-c", "echo hi; exit 3"], env=env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "hi"))
        r = subprocess.run([os.path.join(BIN, "sharedbox-heavy"), "-m", "1G", "sh", "-c",
                            "cat /proc/self/oom_score_adj"], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.stdout.strip(), "900")

    def test_the_queues_mark_names_this_process(self):
        env = dict(os.environ, TREEHOUSE_HEAVY_PLAIN="1", TREEHOUSE_HEAVY_HERE="1", TREEHOUSE_CHECKQ="job:1",
                   SHAREDBOX_LIB=os.path.join(os.path.dirname(BIN), "lib"))
        r = subprocess.run([os.path.join(BIN, "sharedbox-heavy"), "sh", "-c", "echo $TREEHOUSE_CHECKQ $$"], env=env,
                           capture_output=True, text=True, timeout=600)
        mark, pid = r.stdout.split()
        self.assertEqual(mark, f"job:{pid}")

    def test_systemd_run_leaves_the_command_as_it_is(self):
        """systemd-run replaces ${x} and $$ in a command by itself: `rm -rf "${dir}/x"` became `rm -rf /x`."""
        lib = os.path.join(os.path.dirname(BIN), "lib")
        for f in (os.path.join(lib, "sbreqagent.py"), os.path.join(lib, "sbboxaccounts.py")):
            starts = [ln for ln in rd(f).splitlines() if re.search(r'exec systemd-run |= \["systemd-run"|\(\["systemd-run"', ln)]
            self.assertTrue(starts, f)
            for ln in starts:
                self.assertIn("--expand-environment=no", ln, f)

    def test_a_job_stopped_for_its_memory_says_so(self):
        run = load("heavy_run", os.path.join(LIB, "sharedbox-heavy-run"))
        ram = 32 << 30
        self.assertEqual(run.why({"oom": 0, "oom_kill": 0}, "7G", ram), "")
        text = run.why({"oom": 2, "oom_kill": 1}, "7G", ram)
        self.assertIn("own memory limit (7G)", text)
        self.assertIn("heavy -m 14G -- CMD", text)
        self.assertIn("the machine", run.why({"oom": 0, "oom_kill": 1}, "7G", ram))
        self.assertEqual([run.more(*a) for a in (("7G", ram), ("20G", ram), ("24G", ram), ("4096M", ram), ("80M", ram), ("50%", ram))],
                         ["14G", "24G", "", "8G", "1G", ""])

    def test_a_job_stopped_from_outside_says_by_whom(self):
        run = [sys.executable, "-I", os.path.join(LIB, "sharedbox-heavy-run"), "7G", "/bin/sh", "-c"]
        p = subprocess.Popen([*run, "echo up; exec sleep 600"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdout.readline()
        p.terminate()
        err = p.communicate(timeout=60)[1]
        self.assertIn(f"(process {os.getpid()}) stopped it with SIGTERM", err)
        self.assertEqual(p.returncode, -signal.SIGTERM)

    def test_a_job_earlyoom_stopped_says_so(self):
        hr = load("heavy_run", os.path.join(LIB, "sharedbox-heavy-run"))
        with tempfile.TemporaryDirectory() as d:
            log, mine = f"{d}/log", "/user.slice/heavy.slice/run-1.scope"
            os.mkdir(f"{d}/77")
            with open(f"{d}/77/cgroup", "w") as f:
                f.write(f"0::{mine}\n")
            for pid in ("77", "78"):           # 78 is gone before it could be looked at
                subprocess.run([os.path.join(BIN, "sharedbox-stop-note")], check=True, timeout=20, env=dict(
                    os.environ, TREEHOUSE_STOPPED=log, TREEHOUSE_PROC=d, EARLYOOM_PID=pid, EARLYOOM_UID="1000", EARLYOOM_NAME="java x"))
            self.assertEqual(len(rd(log).splitlines()), 2)
            self.assertEqual(hr.freed(0, log, mine), "java_x")
            self.assertIn("almost out of memory", hr.who(None, "java_x"))
            self.assertEqual([hr.freed(0, log, "/other.scope"), hr.freed(time.time() + 9, log, mine), hr.freed(0, log, ""),
                              hr.freed(0, f"{d}/none", mine), hr.who(None, "")], [""] * 5)

    def test_the_process_behind_a_job_changes_nothing(self):
        run = [sys.executable, "-I", os.path.join(LIB, "sharedbox-heavy-run"), "7G", "/bin/sh", "-c"]
        r = subprocess.run([*run, "cat; exit 3"], input="hi", capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (3, "hi", ""))
        self.assertEqual(subprocess.run([*run, "kill -TERM $$"], timeout=60).returncode, -signal.SIGTERM)
        for sig, code in ((signal.SIGTERM, 5), (signal.SIGINT, 6)):   # passed on, and CMD decides how it ends
            p = subprocess.Popen([*run, "trap 'exit 5' TERM; trap 'exit 6' INT; echo up; while :; do sleep 0.1; done"],
                                 stdout=subprocess.PIPE, text=True)
            p.stdout.readline()
            p.send_signal(sig)
            self.assertEqual(p.wait(60), code)
            p.stdout.close()
        p = subprocess.Popen([*run, "echo $$; exec sleep 600"], stdout=subprocess.PIPE, text=True)
        p.stdout.readline()
        p.kill()
        self.assertEqual(p.stdout.read(), "")   # ends only when CMD is gone too
        p.wait(60)
        p.stdout.close()

    def test_usage(self):
        r = subprocess.run([os.path.join(BIN, "sharedbox-heavy")], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)


class Note(unittest.TestCase):
    def test_soft_limit_counts_only_the_account(self):
        box = sbtestenv.load_box()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "slice_path", return_value=d), \
                mock.patch.object(box, "AUTO_STATE", f"{d}/state.json"), mock.patch.object(box, "log_issue") as log:
            def sample(total, own):
                for name, high in (("memory.events", total), ("memory.events.local", own)):
                    with open(f"{d}/{name}", "w") as f:
                        f.write(f"high {high}\n")
                box.auto_issues()

            with open(f"{d}/cpu.stat", "w") as f:
                f.write("throttled_usec 0\n")
            sample(0, 0)
            sample(500, 0)  # only heavy.slice hit its limit
            log.assert_not_called()
            with open(f"{d}/memory.high", "w") as f:
                f.write("1073741824\n")
            sb.write_json(box.AUTO_STATE, {"counters": {"mem_high": 500}})  # old, inclusive counter
            sample(900, 200)  # establish a local baseline on upgrade
            sample(1200, 300)  # exactly 100 local hits: below the reporting threshold
            log.assert_not_called()
            sample(1500, 401)
            log.assert_called_once()
            self.assertIn("RAM soft limit hit 101 times", log.call_args.args[0])

    def test_only_what_nobody_was_told(self):
        box = sbtestenv.load_box()
        said = lambda **d: box.memory_note({"oom_kill": 0, "oom": 0, "oom_own": 0, **d}, "28 GB")  # noqa: E731
        self.assertEqual(said(), "")
        self.assertEqual(said(oom_kill=1, oom=2), "")                       # a job's own limit: `heavy` said it
        self.assertIn("hard RAM limit 28 GB", said(oom_kill=5, oom=5, oom_own=5))
        self.assertIn("2 process(es)", said(oom_kill=3, oom=1))
        self.assertIn("the whole machine ran out", said(oom_kill=3, oom=1))


class Guard(unittest.TestCase):
    def test_agents_only_never_node(self):
        body = rd(os.path.join(BIN, "sharedbox-agent-guard"))
        rx = re.compile(re.search(r"AGENTS='([^']+)'", body).group(1))
        for name in ("claude", "codex", "opencode", "t3", "t3-resource-mon"):
            self.assertTrue(rx.match(name), name)
        for name in ("node", "MainThread", "node-MainThread", "python3", "sshd", "pytest", "claude2"):
            self.assertFalse(rx.match(name), name)


    def test_what_an_agent_starts_does_not_outlive_everybodys_servers(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, comm, uid, score in ((10, "claude", 1000, 200), (11, "bash", 1000, -500), (12, "python3", 1000, -500),
                                          (13, "node", 1000, 200), (14, "sshd", 0, -500), (15, "tailscaled", 0, -900), (16, "cargo", 1000, 900),
                                          (17, "dbus-daemon", 0, 200),
                                          (18, "systemd", 1000, 100), (19, "(sd-pam)", 1000, 100), (20, "python3", 1000, 100)):
                os.mkdir(f"{d}/{pid}")
                for name, text in (("comm", comm), ("status", f"Name:\t{comm}\nUid:\t{uid}\t{uid}"), ("oom_score_adj", score)):
                    with open(f"{d}/{pid}/{name}", "w") as f:
                        f.write(f"{text}\n")
            subprocess.run([os.path.join(BIN, "sharedbox-agent-guard")], env=dict(os.environ, GUARD_ONCE="1", GUARD_PROC=d), check=True, timeout=60)
            got = {int(p): int(rd(f"{d}/{p}/oom_score_adj")) for p in os.listdir(d)}
        self.assertEqual(got, {10: -500, 11: 20, 12: 20, 13: 0, 14: -500, 15: -900, 16: 900, 17: 200,
                               18: 0, 19: 0, 20: 100})


class Sizing(unittest.TestCase):
    def test_auto_and_set(self):
        g = 1 << 30
        self.assertEqual((sb.docker_job_slots({}, 16 * g), sb.docker_job_mem({}, 16 * g)), (2, "4g"))
        self.assertEqual((sb.docker_job_slots({}, 32 * g), sb.docker_job_mem({}, 32 * g)), (5, "8g"))
        self.assertEqual((sb.docker_job_slots({}, 4 * g), sb.docker_job_mem({}, 4 * g)), (1, "4g"))
        self.assertEqual(sb.docker_job_slots({"DOCKER_JOB_SLOTS": "0"}), 0)
        self.assertEqual(sb.docker_job_mem({"DOCKER_JOB_MEM": "6g"}), "6g")

    def test_memory_all_containers_share(self):
        gb = 1 << 30
        self.assertEqual(sb.docker_memory_max({}, total=32 * gb), 19 * gb)
        self.assertEqual(sb.docker_memory_max({"DOCKER_MEMORY_MAX": "12G"}, total=32 * gb), 12 * gb)
        self.assertIsNone(sb.docker_memory_max({"DOCKER_MEMORY_MAX": "off"}, total=32 * gb))
        with mock.patch.object(sb, "user_limits", lambda cfg: {"MEMORY_MAX": "10G"}):   # the account keeps 2 GB
            self.assertEqual(sb.docker_memory_max({}, total=32 * gb, account=True), 8 * gb)


class TuneSetup(unittest.TestCase):
    def setUp(self):
        self.tune = load("sbtune_jobs", os.path.join(LIB, "sharedbox-tune"))
        self.d = tempfile.mkdtemp()
        t = self.tune
        self.saved = (t.LOCAL_BIN, t.REAL_DOCKER, t.JOBS_LOCK, t.subprocess.run, sb.CONF_PATH)
        t.LOCAL_BIN = os.path.join(self.d, "bin")
        os.makedirs(t.LOCAL_BIN)
        t.REAL_DOCKER = os.path.join(self.d, "real-docker")
        open(t.REAL_DOCKER, "w").close()
        t.JOBS_LOCK = os.path.join(self.d, "lock")
        self.calls = []
        t.subprocess.run = lambda cmd, **kw: (self.calls.append(cmd),
                                              subprocess.CompletedProcess(cmd, 0, "", ""))[1]
        self.conf = os.path.join(self.d, "sharedbox.conf")
        with open(self.conf, "w") as f:
            f.write("MEMORY_LOW=16G\n")
        sb.CONF_PATH = self.conf

    def tearDown(self):
        t = self.tune
        (t.LOCAL_BIN, t.REAL_DOCKER, t.JOBS_LOCK, t.subprocess.run, sb.CONF_PATH) = self.saved

    def test_links_the_job_wrappers_once(self):
        t = self.tune
        t.apply_jobs()
        for name, target in t.job_links().items():
            self.assertEqual(os.readlink(os.path.join(t.LOCAL_BIN, name)), target)
        self.assertIn(["systemctl", "enable", "--now", "sharedbox-agent-guard.service"], self.calls)
        self.assertTrue(os.path.exists(t.JOBS_LOCK))
        self.assertNotIn("linked", t.apply_jobs())   # second run: nothing to do

    def test_a_limit_below_what_containers_use_waits(self):
        t, d = self.tune, self.d
        t.CONTAINERS_CG = d
        with mock.patch.object(sb, "docker_memory_max", lambda *a, **k: 8 << 30):
            for used, applied in ((9 << 30, False), (1 << 30, True)):
                with open(os.path.join(d, "memory.current"), "w") as f:
                    f.write(str(used))
                self.calls.clear()
                t.apply_containers()
                self.assertEqual(any("MemoryMax=8589934592" in c for c in self.calls), applied)

    def test_on_nixos_the_guard_is_enabled_by_a_file(self):
        attached = sbtestenv.on_nixos(self)
        self.tune.apply_jobs()
        self.assertTrue(os.path.exists(os.path.join(attached, "multi-user.target.d",
                                                    "50-sharedbox-enable-sharedbox-agent-guard.service.conf")))
        self.assertIn(["systemctl", "start", "sharedbox-agent-guard.service"], self.calls)
        self.assertFalse([c for c in self.calls if c[:2] == ["systemctl", "enable"]])

    def test_own_files_left_alone_and_no_docker_no_link(self):
        t = self.tune
        with open(os.path.join(t.LOCAL_BIN, "heavy"), "w") as f:
            f.write("#!/bin/sh\n")
        os.unlink(t.REAL_DOCKER)
        msg = t.apply_jobs()
        self.assertIn("left alone", msg)
        self.assertFalse(os.path.lexists(os.path.join(t.LOCAL_BIN, "docker")))
        self.assertFalse(os.path.islink(os.path.join(t.LOCAL_BIN, "heavy")))

    def test_set_limit_not_overwritten(self):
        with open(self.conf, "w") as f:
            f.write("DOCKER_JOB_SLOTS=auto\n")
        self.tune.apply_jobs()
        self.assertIn("DOCKER_JOB_SLOTS=auto", rd(self.conf))
        self.assertNotIn("DOCKER_JOB_SLOTS=3", rd(self.conf))


if __name__ == "__main__":
    unittest.main()
