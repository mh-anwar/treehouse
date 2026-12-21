"""Heavy jobs: the `docker` wrapper (job containers take turns and get a memory ceiling, services untouched), `heavy`,
agent-guard's name list, the sizing helpers and `sharedbox-tune` setup (links, the hand-installed version's limit
kept, its leftovers removed). A fake docker records the arguments; no Docker, no root.
    python3 -m unittest tests.test_jobs -v"""

import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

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
        self.d = tempfile.mkdtemp()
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
        for k in ("BOXCAP_OFF", "TREEHOUSE_DOCKER_JOBS", "DOCKER_HOST", "TREEHOUSE_DOCKER_SLOTS"):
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
                          ("--oom-score-adj", "900")):
            self.assertEqual(a[a.index(flag) + 1], val, flag)
        self.assertEqual(a[-2:], ["alpine", "true"])

    def test_callers_flags_win_but_memory_is_capped(self):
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

    def test_never_runs_itself_as_the_real_docker(self):
        # where /usr/bin/docker resolves to the wrapper itself (envfs answers it from the caller's PATH), exec'ing it
        # looped forever: such a candidate is skipped
        loop = os.path.join(self.d, "loop-docker")
        os.symlink(os.path.join(BIN, "sharedbox-docker"), loop)
        env = dict(self.env, TREEHOUSE_REAL_DOCKER=loop)
        r = self.run_docker("ps", env=env)
        if any(os.access(p, os.X_OK) for p in ("/usr/bin/docker", "/run/current-system/sw/bin/docker", "/bin/docker")):
            self.assertNotIn("isn't installed", r.stderr)
        else:
            self.assertEqual(r.returncode, 127)
            self.assertIn("isn't installed", r.stderr)

    def test_auto_sizes_match_python(self):
        with open(self.conf, "w") as f:
            f.write("DOCKER_JOB_SLOTS=auto\n")
        self.run_docker("run", "--rm", "alpine")
        a = self.got()
        self.assertEqual(a[a.index("--memory") + 1], sb.docker_job_mem({}))


class Heavy(unittest.TestCase):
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

    def test_usage(self):
        r = subprocess.run([os.path.join(BIN, "sharedbox-heavy")], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)


class Guard(unittest.TestCase):
    def test_agents_only_never_node(self):
        body = rd(os.path.join(BIN, "sharedbox-agent-guard"))
        rx = re.compile(re.search(r"AGENTS='([^']+)'", body).group(1))
        for name in ("claude", "codex", "opencode", "t3", "t3-resource-mon"):
            self.assertTrue(rx.match(name), name)
        for name in ("node", "MainThread", "node-MainThread", "python3", "sshd", "pytest", "claude2"):
            self.assertFalse(rx.match(name), name)


class Sizing(unittest.TestCase):
    def test_auto_and_set(self):
        g = 1 << 30
        self.assertEqual((sb.docker_job_slots({}, 16 * g), sb.docker_job_mem({}, 16 * g)), (2, "4g"))
        self.assertEqual((sb.docker_job_slots({}, 32 * g), sb.docker_job_mem({}, 32 * g)), (5, "8g"))
        self.assertEqual((sb.docker_job_slots({}, 4 * g), sb.docker_job_mem({}, 4 * g)), (1, "4g"))
        self.assertEqual(sb.docker_job_slots({"DOCKER_JOB_SLOTS": "0"}), 0)
        self.assertEqual(sb.docker_job_mem({"DOCKER_JOB_MEM": "6g"}), "6g")


class TuneSetup(unittest.TestCase):
    def setUp(self):
        self.tune = load("sbtune_jobs", os.path.join(LIB, "sharedbox-tune"))
        self.d = tempfile.mkdtemp()
        t = self.tune
        self.saved = (t.LOCAL_BIN, t.REAL_DOCKER, dict(t.OLD_JOBS), t.OLD_JOBS_DROPINS, t.JOBS_LOCK,
                      t.subprocess.run, sb.CONF_PATH)
        t.LOCAL_BIN = os.path.join(self.d, "bin")
        os.makedirs(t.LOCAL_BIN)
        t.REAL_DOCKER = os.path.join(self.d, "real-docker")
        open(t.REAL_DOCKER, "w").close()
        oldlib = os.path.join(self.d, "boxcap")
        os.makedirs(oldlib)
        open(os.path.join(oldlib, "docker"), "w").close()
        os.symlink(os.path.join(oldlib, "docker"), os.path.join(t.LOCAL_BIN, "docker"))
        t.OLD_JOBS.update(lib=oldlib, conf=os.path.join(self.d, "boxcap.conf"),
                          guard=os.path.join(self.d, "agent-guard.service"))
        with open(t.OLD_JOBS["conf"], "w") as f:
            f.write("BOXCAP_SLOTS=3\nBOXCAP_SLICE=docker-capped.slice\n")
        open(t.OLD_JOBS["guard"], "w").close()
        os.makedirs(os.path.join(self.d, "user@1000.service.d"))
        self.dropin = os.path.join(self.d, "user@1000.service.d", "90-boxcap.conf")
        open(self.dropin, "w").close()
        t.OLD_JOBS_DROPINS = os.path.join(self.d, "user@*.service.d", "90-boxcap.conf")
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
        (t.LOCAL_BIN, t.REAL_DOCKER, old, t.OLD_JOBS_DROPINS, t.JOBS_LOCK, t.subprocess.run, sb.CONF_PATH) = self.saved
        t.OLD_JOBS.clear()
        t.OLD_JOBS.update(old)

    def test_replaces_hand_install_and_keeps_its_limit(self):
        t = self.tune
        msg = t.apply_jobs()
        links = t.job_links()
        self.assertEqual(os.readlink(os.path.join(t.LOCAL_BIN, "docker")), links["docker"])
        self.assertEqual(os.readlink(os.path.join(t.LOCAL_BIN, "heavy")), links["heavy"])
        self.assertIn("DOCKER_JOB_SLOTS=3", rd(self.conf))
        self.assertIn("kept the job limit of 3", msg)
        for p in (t.OLD_JOBS["conf"], t.OLD_JOBS["guard"], self.dropin, t.OLD_JOBS["lib"]):
            self.assertFalse(os.path.exists(p), p)
        self.assertIn(["systemctl", "enable", "--now", "sharedbox-agent-guard.service"], self.calls)
        self.assertTrue(os.path.exists(t.JOBS_LOCK))
        self.assertNotIn("linked", t.apply_jobs())   # second run: nothing to do

    def test_on_nixos_the_guard_is_enabled_by_a_file(self):
        attached = sbtestenv.on_nixos(self)
        self.tune.apply_jobs()
        self.assertTrue(os.path.exists(os.path.join(attached, "multi-user.target.d",
                                                    "50-sharedbox-enable-sharedbox-agent-guard.service.conf")))
        self.assertIn(["systemctl", "start", "sharedbox-agent-guard.service"], self.calls)
        self.assertFalse([c for c in self.calls if c[:2] == ["systemctl", "enable"]])

    def test_own_files_left_alone_and_no_docker_no_link(self):
        t = self.tune
        os.unlink(os.path.join(t.LOCAL_BIN, "docker"))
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
