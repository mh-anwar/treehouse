"""box team merge: choosing checks, order, batches, landing and what happens when any of it goes wrong.

Real git repositories in a temp folder, made-up checks (a small program on PATH that looks at the files it finds and writes
down that it ran), and stand-ins for the parts that publish and review. Run: python3 -m unittest tests/test_team_merge.py"""

import contextlib
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbteam  # noqa: E402
import sbteamattempt  # noqa: E402
import sbteamchecks as checks  # noqa: E402
import sbteammerge as merge  # noqa: E402
import sbteamplan  # noqa: E402
import sbteamreview  # noqa: E402

MAP = """
version = 1
land = "push"
targets = ["main"]
required = ["suite"]

[checks.suite]
run = ["fake-check", "suite"]
runner = "plain"
[checks.ui]
run = ["fake-check", "ui"]
runner = "plain"
[checks.api]
run = ["fake-check", "api"]
runner = "plain"

[paths]
"ui/*.js" = ["ui"]
"api/**" = ["api"]
"docs/**" = []
"""

# fails when a file called bad is there, or both halves of something that doesn't fit together
FAKE = """#!{python}
import os, sys, time
name = sys.argv[1]
with open(os.environ["RUNLOG"], "a") as f:
    f.write(name + " " + os.getcwd() + "\\n")
here = {{f for _, _, fs in os.walk(".") for f in fs}}
print("output of", name, os.getcwd(), "token=" + "ghp_" + "a" * 36)
if "slow" in here:
    time.sleep(60)
if "wait" in here:
    open(os.environ["RUNLOG"] + ".waiting", "w").close()
    while not os.path.exists(os.environ["RUNLOG"] + ".go"):
        time.sleep(0.02)
if "messy" in here:
    open("tracked.txt", "w").write("changed by a check")
    os.remove(".git")
if "once" in here and not os.path.exists(os.environ["RUNLOG"] + ".once"):
    open(os.environ["RUNLOG"] + ".once", "w").close()
    sys.exit(1)
if name + "-none" in here:
    sys.exit(5)
if "left" in here and "right" in here or any(f.startswith("bad") for f in here):
    print("it is broken")
    sys.exit(1)
"""


def git(*args, cwd=None, ok=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if ok and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


class Globs(unittest.TestCase):
    def test_exact(self):
        for pattern, path, want in (
                ("ui/*.js", "ui/app.js", True), ("ui/*.js", "ui/logo.svg", False), ("ui/*.js", "ui/sub/app.js", False),
                ("ui/*.js", "gui/app.js", False), ("ui/*.js", "ui/app.jsx", False), ("ui/*.js", "ui/app.js\n", False),
                ("ui/**", "ui/a/b.js", True), ("ui/**", "ui", False), ("**/test_*.py", "test_a.py", True),
                ("**/test_*.py", "a/b/test_a.py", True), ("a/**/z", "a/z", True), ("a/**/z", "a/b/c/z", True), ("a/**/z", "ab/z", False),
                ("v[0-9].txt", "v3.txt", True), ("v[!0-9].txt", "v3.txt", False), ("a[!b]c", "a/c", False), ("a?c", "a/c", False),
                ("a.b", "axb", False), ("*", ".hidden", True)):
            self.assertEqual(checks.matches(pattern, path), want, (pattern, path))

    def test_unclear_patterns_are_refused(self):
        for bad in ("", "/etc/x", "ui/", "../x", "a//b", "./a", "a**", "a/**b/c", "a[", "a[]", "a[z-a]", "a\\*", "a\nb", 3):
            with self.assertRaises(checks.BadMap, msg=bad):
                checks.glob(bad)


class TheMap(unittest.TestCase):
    def test_reads(self):
        m = checks.parse(MAP.encode())
        self.assertEqual((m["land"], m["required"], m["batch"], sorted(m["wide"])), ("push", ["suite"], 16, ["api", "suite", "ui"]))

    def test_anything_unclear_is_an_error_and_never_an_empty_list(self):
        for old, new in (("version = 1", "version = 2"), ("version = 1", "version = true"), ("version = 1", ""), ("version = 1", "version = 1\nnew = 1"),
                         ('["suite"]', "[]"), ('["suite"]', '["nope"]'), ('["suite"]', '"suite"'), ('"push"', '"yes"'), ('"push"', "true"),
                         ('["main"]', "[]"), ('["main"]', '["../x"]'), ('runner = "plain"', ""), ('runner = "plain"', 'runner = "bash"'),
                         ('["fake-check", "ui"]', '"fake-check ui"'), ('["fake-check", "ui"]', "[]"), ('["fake-check", "ui"]', '["fake-check", 1]'),
                         ('"ui/*.js" = ["ui"]', '"ui/*.js" = ["gui"]'), ('"ui/*.js" = ["ui"]', '"ui/*.js" = "ui"'), ('"ui/*.js"', '"/ui/*.js"'),
                         ("[paths]", "[paths"), ("[checks.ui]", "[checks.suite]"), ("[checks.ui]", "[checks.UI]"),
                         ("version = 1", "version = 1\nbatch = 0"), ("version = 1", 'version = 1\nflaky = "ignore"'),
                         ('[checks.ui]', '[checks.ui]\ndir = "../.."'), ('[checks.ui]', '[checks.ui]\ntimeout = true')):
            self.assertIn(old, MAP)
            with self.assertRaises(checks.BadMap, msg=new):
                checks.parse(MAP.replace(old, new, 1).encode())
        for data in (b"", b"\xff\xfe", b"[]", b"a = " + b"[" * 5000):
            with self.assertRaises(checks.BadMap):
                checks.parse(data)

    def pick(self, *paths, text=MAP, wide=()):
        return checks.select(checks.parse(text.encode()), [p if isinstance(p, tuple) else (p, "") for p in paths], wide)

    def test_paths_choose_checks(self):
        s = self.pick("ui/app.js")
        self.assertEqual((s["checks"], s["wide"]), (["ui", "suite"], []))
        self.assertEqual(self.pick("docs/a.md")["checks"], ["suite"])
        self.assertEqual(self.pick("ui/app.js", "api/x.py")["checks"], ["ui", "api", "suite"])

    def test_what_widens(self):
        for paths in (["ui/logo.svg"], ["docs/a.md", "other.txt"], ["api/package-lock.json"], ["api/pyproject.toml"], [".treehouse/checks.toml"],
                      [".github/workflows/x.yml"], [("docs/a", "link")], [("docs/a", "module")], []):
            s = self.pick(*paths)
            self.assertEqual(sorted(s["checks"]), ["api", "suite", "ui"], paths)
            self.assertTrue(s["wide"], paths)
        shared = MAP.replace("version = 1", 'version = 1\nshared = ["api/types/**"]')
        self.assertIn("shared", self.pick("api/types/a.py", text=shared)["wide"][0])
        self.assertTrue(self.pick("docs/a", wide=["because"])["wide"])

    def test_the_same_command_runs_once(self):
        same = MAP.replace('["fake-check", "ui"]', '["fake-check", "suite"]')
        s = self.pick("ui/app.js", text=same)
        self.assertEqual(s["checks"], ["suite"])
        self.assertIn("also as ui", s["why"]["suite"])


class Verdicts(unittest.TestCase):
    def test_exit_codes_are_read_per_runner(self):
        for runner, code, out, want in (
                ("pytest", 0, "3 passed", "passed"), ("pytest", 5, "", "empty"), ("pytest", 1, "", "failed"), ("pytest", 4, "", "failed"),
                ("plain", 5, "", "failed"), ("plain", 0, "", "passed"), ("plain", 124, "", "timeout"), ("plain", -9, "", "failed"),
                ("unittest", 0, "Ran 3 tests in 0.1s\n\nOK", "passed"), ("unittest", 0, "Ran 0 tests in 0.0s\n\nOK", "empty"),
                ("unittest", 5, "Ran 0 tests in 0.0s", "empty"), ("unittest", 0, "", "empty"), ("unittest", 1, "Ran 3 tests in 1s", "failed"),
                ("node", 0, "# tests 4", "passed"), ("node", 0, "\u2139 tests 0", "empty"),
                ("jest", 0, "No tests found, exiting with code 0", "empty"), ("jest", 1, "No tests found, exiting with code 1", "empty"),
                ("jest", 0, "Tests:       1 failed, 3 passed, 4 total", "passed"),
                ("vitest", 0, "\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m3 passed\x1b[39m\x1b[22m\x1b[90m (3)\x1b[39m", "passed"),
                ("vitest", 0, "No test files found, exiting with code 0", "empty"),
                ("go", 0, "ok  \texample.net/a\t0.01s", "passed"), ("go", 0, "?   \texample.net/a\t[no test files]", "empty"),
                ("go", 0, "ok  \texample.net/a\t0.01s [no tests to run]", "empty"),
                ("cargo", 0, "running 0 tests\nrunning 2 tests\n", "passed"), ("cargo", 0, "running 0 tests\n", "empty"), ("cargo", 101, "running 2 tests", "failed"),
                ("plain", 143, "[treehouse] this job was stopped because it reached its own memory limit (4G).", "stopped")):
            self.assertEqual(checks.judge(runner, code, out)[0], want, (runner, code, out))

    def test_a_time_limit_ends_the_check_and_what_it_started(self):
        limit = shutil.which("timeout")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(checks.shutil, "which", {"timeout": limit}.get):
            c = {"run": ["sh", "-c", "sleep 300 & echo $! > pid; wait"], "runner": "plain", "dir": ".", "timeout": 1, "portable": False}
            r = checks.run("x", c, d, os.path.join(d, "log"))
            self.assertEqual(r["outcome"], "timeout")
            with open(os.path.join(d, "pid")) as f:
                pid = f.read().strip()
            time.sleep(0.1)
            with contextlib.suppress(OSError), open(f"/proc/{pid}/stat") as f:
                self.assertIn(") Z", f.read())

    def test_only_a_portable_check_may_run_on_another_machine(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": "/somewhere", "TREEHOUSE_ROUTE": ""}):
            here, anywhere = checks.environment(), checks.environment(True)
        self.assertEqual((here["TREEHOUSE_ROUTE"], here["TREEHOUSE_HEAVY_HERE"], anywhere["TREEHOUSE_ROUTE"]), ("local", "1", ""))
        self.assertNotIn("GIT_DIR", {**here, **anywhere})

    def test_a_folder_that_is_a_link_is_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            os.symlink("/", os.path.join(d, "ui"))
            c = {"run": ["true"], "runner": "plain", "dir": "ui", "timeout": 5, "portable": False}
            self.assertEqual(checks.run("x", c, d, os.path.join(d, "log"))["outcome"], "failed")
            self.assertIsNone(checks.inside(d, "ui/etc"))


class Base(unittest.TestCase):
    conf = MAP

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="merge-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        home, bin_ = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "bin")
        self.log = os.path.join(self.tmp, "runs.log")
        os.makedirs(home)
        os.makedirs(bin_)
        for name, text in (("fake-check", FAKE.format(python=sys.executable)), ("heavy", '#!/bin/sh\necho heavy >> "$RUNLOG.heavy"\nshift\nexec "$@"\n')):
            with open(os.path.join(bin_, name), "w") as f:
                f.write(text)
            os.chmod(os.path.join(bin_, name), 0o755)
        with open(os.path.join(home, ".gitconfig"), "w") as f:
            f.write("[user]\n\tname = ada\n\temail = ada@example.net\n[init]\n\tdefaultBranch = main\n[protocol \"file\"]\n\tallow = always\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_", "BOX_TEAM", "T3CODE"))}
        env.update(HOME=home, SHAREDBOX_TEAMS=os.path.join(self.tmp, "teams"), RUNLOG=self.log, PATH=bin_ + ":" + os.environ["PATH"])
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.tdir = os.path.join(self.tmp, "teams", "alpha")
        os.makedirs(self.tdir)
        open(os.path.join(self.tdir, sbteam.BOARD), "w").close()
        self.repo = os.path.join(self.tdir, sbteam.REPO)
        git("init", "-q", "--bare", self.repo)
        self.live = os.path.join(self.tmp, "live")          # somebody's checkout, with work in it
        git("clone", "-q", self.repo, self.live)
        self.write(self.live, {".treehouse/checks.toml": self.conf, "tracked.txt": "one\n", "shared.txt": "a\nb\nc\n"})
        self.commit(self.live, "start")
        git("push", "-q", "origin", "main", cwd=self.live)
        self.write(self.live, {"tracked.txt": "not saved yet\n", "new.txt": "mine\n"})
        self.before = self.snapshot()
        # stand-ins for the neighbouring parts
        self.rows, self.plans, self.verdicts = {}, {}, {}

        def newest(k, stage="build"):
            return ([a for a in self.rows.get(k["id"], []) if a["stage"] == stage] or [None])[-1]

        def put(state, ev):
            for i, k in state["tasks"].items():
                k["plan"], k["attempts"] = self.plans.get(i, {}), self.rows.get(i, [])
        def blockers(state, k):
            return [{"task": i if i in state["tasks"] else None, "why": "waits"} for i in self.plans.get(k["id"], {}).get("needs", ())
                    if isinstance(i, int) and (state["tasks"].get(i) or {}).get("state") != "done"]

        def managed(state, ev):         # an attempt's task isn't finished by hand
            if ev["type"] == "done" and self.rows.get(ev.get("task")) and not self.entry(ev["task"]):
                return "This task has managed work."
        for mod, name, fn in ((sbteamattempt, "published", lambda k, stage="build": (newest(k, stage) or {}).get("commit", "")),
                              (sbteamattempt, "current", newest), (sbteamplan, "fold", put),
                              (sbteamattempt, "fold", lambda state, ev: None), (sbteamattempt, "check", managed), (sbteamplan, "blockers", blockers),
                              (sbteamplan, "check", lambda state, ev: None), (sbteamreview, "check", lambda state, ev: None),
                              (sbteamreview, "fold", lambda state, ev: None),
                              (sbteamreview, "verdict", lambda k, build, test="": self.verdicts.get(k["id"], "not-needed"))):
            p = mock.patch.object(mod, name, fn, create=True)
            p.start()
            self.addCleanup(p.stop)

    def snapshot(self):
        return (git("status", "--porcelain=v2", "--branch", cwd=self.live), git("stash", "list", cwd=self.live), git("worktree", "list", cwd=self.live),
                sorted((os.path.join(d, f), os.lstat(os.path.join(d, f)).st_mtime_ns) for d, _, fs in os.walk(self.live) for f in fs
                       if "/.git" not in d))

    def write(self, where, files):
        for path, text in files.items():
            full = os.path.join(where, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(full)
            if text is None:
                continue
            if isinstance(text, tuple):
                os.symlink(text[0], full)
                continue
            with open(full, "w") as f:
                f.write(text)

    def commit(self, where, message):
        git("add", "-A", "--force", cwd=where)
        git("commit", "-q", "--allow-empty", "-m", message, cwd=where)
        return git("rev-parse", "HEAD", cwd=where)

    def worker(self, files, on="origin/main", branch=None, message="work"):
        """A teammate's change: its commit, pushed as a branch."""
        d = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.repo, d)
        git("checkout", "-q", "--detach", on, cwd=d)
        self.write(d, files)
        sha = self.commit(d, message)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch or 'work-' + sha[:8]}", cwd=d)
        return sha

    def task(self, files=None, on="origin/main", commit=None, submit=True, plan=None, title="a change", stage="build"):
        i = sbteam.append(self.tdir, {"type": "task", "text": title})["id"]
        sbteam.append(self.tdir, {"type": "claim", "task": i, "as": "worker"})
        self.plans[i] = plan or {}
        if files is not None or commit:
            self.publish(i, commit or self.worker(files, on))
            if submit:
                self.assertEqual(self.box("submit", i)[0], 0)
        return i

    def publish(self, i, commit, stage="build"):
        self.rows.setdefault(i, []).append({
            "stage": stage, "commit": commit, "state": "published", "gen": 1, "who": f"{sbteam.me()}/worker", "launch": "one", "base": "0" * 40,
            "out": "work", "until": 0, "started": 1, "last": 1, "event": 1})

    def box(self, *args):
        """(exit code, answer) of `box team --json merge ...`."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sbteam.main(["--team", "alpha", "--as", "lead", "merge", *map(str, args), "--json"], {})
        return code, json.loads(out.getvalue())

    def state(self):
        return sbteam.fold(sbteam.read_events(self.tdir)[0])

    def entry(self, i):
        return merge.queue(self.state())["entries"].get(i)

    def main(self):
        return git("rev-parse", "main", cwd=self.repo)

    def on_main(self, path):
        return git("cat-file", "-e", f"main:{path}", cwd=self.repo, ok=False) == "" and bool(git("ls-tree", "main", "--", path, cwd=self.repo))

    def ran(self, name=None):
        try:
            with open(self.log) as f:
                rows = [ln.split(" ")[0] for ln in f]
        except FileNotFoundError:
            rows = []
        return rows if name is None else rows.count(name)

    def advance(self, files, message="somebody else"):
        d = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.repo, d)
        self.write(d, files)
        sha = self.commit(d, message)
        git("push", "-q", "origin", "HEAD:main", cwd=d)
        return sha

    def hook(self, name, text):
        path = os.path.join(self.repo, "hooks", name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + text)
        os.chmod(path, 0o755)

    def tearDown(self):
        self.assertEqual(self.snapshot(), self.before, "somebody's checkout changed")
        left = [os.path.join(d, x) for d, ds, _ in os.walk(os.path.join(self.tmp, "home", ".sharedbox")) for x in ds if x.startswith("tree")
                and os.path.basename(os.path.dirname(d)) == "runs"]
        self.assertEqual(left, [], "a working copy was left behind")


class Landing(Base):
    def test_two_unrelated_changes_land_together_with_one_suite_run(self):
        a, b = self.task({"ui/app.js": "x"}), self.task({"api/x.py": "y"})
        code, r = self.box("land")
        self.assertEqual((code, [x["tasks"] for x in r["landed"]]), (0, [[a, b]]), r)
        self.assertEqual(sorted(self.ran()), ["api", "suite", "ui"])
        self.assertTrue(self.on_main("ui/app.js") and self.on_main("api/x.py"))
        self.assertEqual(self.main(), r["landed"][0]["commit"])
        k = self.state()["tasks"]
        self.assertEqual((k[a]["state"], k[b]["state"], k[a]["accepted"]), ("done", "done", self.main()))
        self.assertTrue(os.path.exists(self.log + ".heavy"))
        event = sbteam.read_events(self.tdir)[0][-2]                 # whoever waits for one of them hears of it
        self.assertEqual(merge.landed(event), [a, b])
        self.assertTrue(sbteam.relevant(event, "bob", "", f"task:{b}") and sbteam.relevant(event, "bob", "", "me", {a}))
        self.assertFalse(sbteam.relevant(event, "bob", "", "task:99") or sbteam.relevant(event, "bob", "", "me", {99}))
        counts = self.box("status")[1]["counts"]
        self.assertEqual((counts["runs"], counts["landed"], counts["runs_avoided"], counts["recovery_runs"]), (1, 2, 1, 0))
        self.assertEqual(self.box("land")[1]["landed"], [])          # nothing left, nothing runs again
        self.assertEqual(self.ran("suite"), 1)
        self.assertEqual(self.box("submit", a)[0], 0)                # asked again after a lost answer
        self.assertEqual(self.entry(a)["state"], "landed")

    def test_preview_and_check_push_nothing_and_a_green_check_counts_for_the_landing(self):
        a, start = self.task({"ui/app.js": "x"}), self.main()
        size = os.path.getsize(os.path.join(self.tdir, sbteam.BOARD))
        r = self.box("preview")[1]
        self.assertEqual(([b["task"] for b in r["batch"]], [c["check"] for c in r["checks"]], r["widened"]), ([a], ["ui", "suite"], []))
        self.assertEqual((self.ran(), size), ([], os.path.getsize(os.path.join(self.tdir, sbteam.BOARD))))
        self.assertEqual(self.box("check")[1]["passed"][0]["tasks"], [a])
        self.assertEqual((self.main(), self.state()["tasks"][a]["state"]), (start, "claimed"))
        code, r = self.box("land")
        self.assertEqual((code, len(r["landed"]), self.ran("suite")), (0, 1, 1), r)

    def test_a_green_check_counts_for_nothing_after_the_target_moved(self):
        self.task({"ui/app.js": "x"})
        self.box("check")
        self.advance({"docs/other.md": "x"})
        self.box("land")
        self.assertEqual(self.ran("suite"), 2)

    def test_a_green_check_counts_for_nothing_with_another_toolchain(self):
        self.task({"ui/app.js": "x"})
        self.box("check")
        with mock.patch.object(checks, "toolchain", lambda *a: "another compiler"):
            self.box("land")
        self.assertEqual(self.ran("suite"), 2)

    def test_a_pass_that_somebody_wrote_on_the_board_is_not_believed(self):
        a = self.task({"bad": "x"})
        c = self.entry(a)["commit"]
        with open(os.path.join(self.tdir, sbteam.BOARD), "a") as f:
            f.write(json.dumps({"id": 90, "ts": time.time(), "by": "bob", "type": "merge", "op": "result", "repo": "team", "target": "main",
                                "run": "a" * 12, "tasks": [a], "outcome": "passed", "commit": c}) + "\n")
            f.write(json.dumps({"id": 91, "ts": time.time(), "by": "bob", "type": "merge", "op": "push", "repo": "team", "target": "main",
                                "run": "a" * 12, "commit": self.main(), "base": self.main(), "members": [[a, c, ""]]}) + "\n")
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]), r)

    def test_a_stacked_pair_lands_in_order(self):
        first = self.worker({"api/a.py": "1"})
        second = self.worker({"api/b.py": "2"}, on=first)
        child = self.task(commit=second, submit=False)
        parent = self.task(commit=first, submit=False)
        self.plans[child] = {"parent": parent}
        self.assertEqual(self.box("submit", child)[0], 0)
        r = self.box("land")[1]
        self.assertEqual(r["landed"], [])                      # the parent isn't in the queue yet
        self.assertIn(f"#{parent}", r["waiting"][0]["why"])
        self.box("submit", parent)
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [parent, child])

    def test_a_stack_nobody_declared_is_found_in_the_history(self):
        first = self.worker({"api/a.py": "1"})
        parent = self.task(commit=first, submit=False)
        child = self.task(commit=self.worker({"api/b.py": "2"}, on=first))
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["waiting"][0]["task"]), ([], child))
        self.assertIn(f"#{parent}", r["waiting"][0]["why"])
        self.assertFalse(self.on_main("api/a.py"))

    def test_work_on_an_older_version_of_its_parent_waits(self):
        first = self.worker({"api/a.py": "1"})
        parent = self.task(commit=first)
        child = self.task(commit=self.worker({"api/b.py": "2"}, on=first), plan={"parent": parent})
        self.publish(parent, self.worker({"api/a.py": "one"}))        # made anew, not on top of the old one
        self.box("submit", parent)
        r = self.box("land")[1]
        self.assertEqual(r["landed"][0]["tasks"], [parent])
        self.assertEqual(self.entry(child)["state"], "queued")
        self.assertIn("submit it again", r["waiting"][0]["why"])
        self.assertIn("older version", self.box("land")[1]["waiting"][0]["why"])      # also once the parent is done

    def test_needs_priority_and_a_task_that_only_groups(self):
        group = self.task()
        a = self.task({"docs/a": "1"}, plan={"parent": group})
        b = self.task({"docs/b": "1"}, plan={"priority": "urgent"})
        c = self.task({"docs/c": "1"}, plan={"needs": [a]})
        d = self.task({"docs/d": "1"}, plan={"needs": [group]})
        e = self.task({"docs/e": "1"})
        self.plans[e] = {"needs": [d, 999, "x", None]}
        r = self.box("preview")[1]
        self.assertEqual([x["task"] for x in r["batch"]], [b, a, c])
        self.assertEqual({w["task"] for w in r["waiting"]}, {d, e})

    def test_changes_that_wait_for_each_other_are_shown(self):
        a, b = self.task({"docs/a": "1"}), self.task({"docs/b": "1"})
        self.plans.update({a: {"needs": [b]}, b: {"needs": [a]}})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [w["task"] for w in r["waiting"]]), ([], [a, b]))
        self.assertIn("wait for each other", r["waiting"][0]["why"])

    def test_a_file_the_task_did_not_announce_widens(self):
        a = self.task({"ui/app.js": "x", "api/x.py": "y"}, plan={"paths": ["ui/*.js"]})
        r = self.box("preview", a)[1]
        self.assertIn("api/x.py", r["widened"][0])
        self.assertEqual(sorted(c["check"] for c in r["checks"]), ["api", "suite", "ui"])
        self.plans[a] = {"paths": ["ui", "api/**"]}
        self.assertEqual(self.box("preview", a)[1]["widened"], [])

    def test_a_rename_and_a_removal_count_with_the_old_path(self):
        self.advance({"api/old.py": "same text\n" * 9})
        self.task({"api/old.py": None, "docs/new.py": "same text\n" * 9})
        self.assertIn("api", [c["check"] for c in self.box("preview")[1]["checks"]])

    def test_independent_tests_land_with_the_change(self):
        a = self.task({"api/x.py": "1"}, submit=False)
        self.publish(a, self.worker({"api/test_x.py": "1"}), "test")
        self.verdicts[a] = "waiting"
        self.assertEqual(self.box("submit", a)[0], 1)
        self.verdicts[a] = "passed"
        self.box("submit", a)
        self.assertEqual(self.box("land")[0], 0)
        self.assertTrue(self.on_main("api/x.py") and self.on_main("api/test_x.py"))

    def test_new_commit_new_tests_or_a_new_verdict_hold_a_queued_change(self):
        a = self.task({"api/x.py": "1"})
        self.verdicts[a] = "failed"
        self.assertIn("review failed", self.box("land")[1]["waiting"][0]["why"])
        del self.verdicts[a]
        self.publish(a, self.worker({"api/test_x.py": "1"}), "test")
        self.assertIn("tests changed", self.box("land")[1]["waiting"][0]["why"])
        self.publish(a, self.worker({"api/x.py": "2"}))
        self.assertIn("newer commit", self.box("land")[1]["waiting"][0]["why"])
        self.assertEqual(self.ran(), [])

    def test_already_on_the_target(self):
        """Merged by hand: the queue still checks what is there, and pushes nothing."""
        sha = self.worker({"docs/a": "1"})
        git("push", "-q", self.repo, f"{sha}:refs/heads/main", cwd=self.fetchable(sha))
        a = self.task(commit=sha)
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0], self.main()), ({"commit": sha, "tasks": [a]}, sha), r)
        self.assertEqual(sorted(self.ran()), ["api", "suite", "ui"])

    def fetchable(self, sha):
        d = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.repo, d)
        return d


class Failing(Base):
    def test_a_conflict_goes_back_with_its_files_and_the_rest_lands(self):
        a = self.task({"shared.txt": "one\nb\nc\n"})
        b = self.task({"shared.txt": "two\nb\nc\n"})
        c = self.task({"docs/c": "1"})
        code, r = self.box("land")
        self.assertEqual((code, [x["tasks"] for x in r["landed"]]), (1, [[a, c]]), r)
        self.assertEqual((r["back"][0]["task"], r["back"][0]["kind"], r["back"][0]["paths"]), (b, "conflict", ["shared.txt"]))
        k = self.state()["tasks"][b]
        self.assertEqual(k["state"], "blocked")
        self.assertIn("shared.txt", k["note"])
        # brought up to date, it lands
        self.publish(b, self.worker({"shared.txt": "one and two\nb\nc\n"}))
        self.box("submit", b)
        self.assertEqual(self.state()["tasks"][b]["state"], "claimed")
        self.assertEqual(self.box("land")[0], 0)

    def test_one_failing_member_is_found_and_the_others_land(self):
        ids = [self.task({f"docs/{n}": "1"}) for n in "abcd"]
        bad = self.task({"docs/bad": "1"})
        needs_bad = self.task({"docs/f": "1"}, plan={"needs": [bad]})
        r = self.box("land")[1]
        self.assertEqual(sorted(i for x in r["landed"] for i in x["tasks"]), ids, r)
        self.assertEqual([b["task"] for b in r["back"]], [bad])
        self.assertEqual([w["task"] for w in r["waiting"]], [needs_bad])
        b = r["back"][0]
        self.assertEqual((b["check"], b["command"], b["code"]), ("suite", "fake-check suite", 1))
        self.assertIn("it is broken", b["output"])
        for secret in ("ghp_", self.tmp):
            self.assertNotIn(secret, json.dumps(self.entry(bad)) + self.state()["tasks"][bad]["note"])
        self.assertFalse(self.on_main("docs/bad"))
        self.assertGreater(self.box("status")[1]["counts"]["recovery_runs"], 0)

    def test_the_parent_lands_when_only_the_child_fails(self):
        first = self.worker({"docs/a": "1"})
        a = self.task(commit=first)
        b = self.task(commit=self.worker({"docs/bad": "1"}, on=first), plan={"parent": a})
        r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], [x["task"] for x in r["back"]]), ([[a]], [b]))

    def test_each_green_alone_but_not_together_also_under_a_deadline(self):
        a, b = self.task({"docs/left": "1"}), self.task({"docs/right": "1"})
        c = self.task({"docs/c": "1"})
        for i in (a, b):
            self.assertEqual(self.box("check", i)[0], 0)
        fold = sbteamreview.fold

        def deadline(state, ev):
            fold(state, ev)
            state["freeze"] = {"mode": "deadline", "why": "demo", "by": "ada", "ts": 1}
        with mock.patch.object(sbteamreview, "fold", deadline):
            r = self.box("land")[1]
        self.assertEqual(sorted(i for x in r["landed"] for i in x["tasks"]), [a, c], r)
        self.assertEqual([x["task"] for x in r["back"]], [b])
        self.assertIn(f"tested together with #{a}", r["back"][0]["why"])

    def test_a_long_queue_makes_batches_and_skips_nothing(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.repo, d)
        shas = []
        for n in range(16):
            git("checkout", "-q", "--detach", "origin/main", cwd=d)
            self.write(d, {f"docs/{n}": "1"})
            shas.append(self.commit(d, "work"))
            git("push", "-q", "origin", f"HEAD:refs/heads/w{n}", cwd=d)
        ids = [self.task(commit=s) for s in shas[:15]]
        self.assertEqual(len(self.box("preview")[1]["batch"]), 15)
        ids.append(self.task(commit=shas[15]))
        r = self.box("preview")[1]
        self.assertEqual((len(r["batch"]), [c["check"] for c in r["checks"]], r["later"]), (16, ["suite"], []))
        with mock.patch.object(merge, "queue", wraps=merge.queue):
            state = {**self.state(), "freeze": {"mode": "deadline"}}
        ctx = sbteam.Context("alpha", self.tdir, sbteam.me(), "lead", {}, None)
        m = merge.Mirror(ctx, self.repo, "team")
        p = merge.arrange(state, m, checks.parse(self.conf.encode()), "team main", self.main())
        self.assertEqual((sum(map(len, p["batch"])), len(p["later"])), (8, 8))
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.ran("suite")), (ids, 1))

    def test_a_check_that_passes_the_second_time_is_held_and_both_results_stay(self):
        a = self.task({"docs/once": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["back"], self.ran("suite")), ([], [], 2))
        self.assertIn("then passed on the same commit", r["stopped"])
        run = self.box("status")[1]["runs"][-1]
        self.assertEqual((run["outcome"], [t["outcome"] for t in run["tries"]]), ("flaky", ["failed", "passed"]))
        self.assertIn("passed", self.entry(a)["why"])

    def test_the_budget_ends_a_search_and_blames_nobody(self):
        for n in range(4):
            self.task({f"docs/bad{n}": "1"})
        r = self.box("land", "--budget", 3)[1]
        self.assertEqual((r["landed"], r["back"], r["runs"], len(r["waiting"])), ([], [], 3, 4))
        self.assertIn("limit of test runs", r["stopped"])

    def test_a_broken_target_blames_nobody(self):
        self.advance({"bad": "1"})
        a = self.task({"docs/a": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["back"], self.entry(a)["state"]), ([], "queued"))
        self.assertIn("main itself fails", r["stopped"])

    def test_a_check_changes_files_and_the_next_one_starts_clean(self):
        a = self.task({"docs/messy": "1", "api/x.py": "1"})
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [a])
        self.assertEqual(git("show", "main:tracked.txt", cwd=self.repo), "one")

    def test_focused_runs_only_what_the_paths_need(self):
        a = self.task({"ui/app.js": "1"})
        size = os.path.getsize(os.path.join(self.tdir, sbteam.BOARD))
        self.assertEqual((self.box("check", a, "--focused")[0], self.ran()), (0, ["ui"]))
        self.assertEqual(size, os.path.getsize(os.path.join(self.tdir, sbteam.BOARD)))
        self.box("land")
        self.assertEqual(self.ran(), ["ui", "ui", "suite"])       # it was no permission to land


class NoTests(Base):
    conf = MAP.replace('run = ["fake-check", "ui"]\nrunner = "plain"', 'run = ["fake-check", "ui"]\nrunner = "pytest"').replace(
        'run = ["fake-check", "suite"]\nrunner = "plain"', 'run = ["fake-check", "suite"]\nrunner = "pytest"')

    def test_a_chosen_check_without_tests_means_the_wide_one(self):
        self.task({"ui/ui-none": "1", "ui/app.js": "1"}, plan={})
        r = self.box("check")[1]
        self.assertEqual((sorted(self.ran()), len(r["passed"])), (["api", "suite", "ui"], 1), r)

    def test_a_chosen_check_without_tests_widens_by_itself(self):
        self.advance({"ui/ui-none": "1"})
        self.task({"ui/app.js": "1"})
        r = self.box("check")[1]
        self.assertEqual(sorted(self.ran()), ["api", "suite", "ui"])
        self.assertIn("found no tests", " ".join(r["passed"][0]["widened"]))

    def test_the_required_check_without_tests_never_passes(self):
        a = self.task({"docs/suite-none": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]))
        self.assertIn("found no tests", r["back"][0]["why"])


class TheProjectDecides(Base):
    def test_without_the_file_there_is_no_queue(self):
        self.advance({checks.FILE: None})
        i = self.task({"docs/a": "1"}, submit=False)
        for op in (("submit", i), ("preview",), ("check",), ("land",)):
            code, r = self.box(*op)
            self.assertEqual(code, 1)
            self.assertIn("hasn't turned the merge queue on", r["error"])

    def test_a_list_that_cannot_be_read_holds_everything(self):
        self.task({"docs/a": "1"})
        for files in ({checks.FILE: "version = 1\n"}, {checks.FILE: ("../elsewhere.toml",)}):
            self.advance(files)
            code, r = self.box("land")
            self.assertEqual((code, self.ran()), (1, []))
            self.assertIn("can't be used", r["error"])

    def test_landing_is_its_own_permission(self):
        self.advance({checks.FILE: MAP.replace('land = "push"', "")})
        a, start = self.task({"docs/a": "1"}), None
        start = self.main()
        code, r = self.box("land")
        self.assertEqual((code, self.main(), self.ran()), (1, start, []))
        self.assertIn("doesn't let the queue land", r["error"])
        self.assertEqual(self.box("check")[1]["passed"][0]["tasks"], [a])

    def test_a_change_cannot_choose_its_own_checks(self):
        easy = MAP.replace('["fake-check", "suite"]', '["true"]').replace('["fake-check", "ui"]', '["true"]').replace('["fake-check", "api"]', '["true"]')
        a = self.task({checks.FILE: easy, "docs/bad": "1"})
        r = self.box("land")[1]
        self.assertEqual(([b["task"] for b in r["back"]], r["landed"]), ([a], []))
        self.assertGreater(self.ran("suite") + self.ran("ui") + self.ran("api"), 0)

    def test_a_change_that_breaks_the_list_goes_back(self):
        a = self.task({checks.FILE: "version = 1\n"})
        r = self.box("land")[1]
        self.assertEqual(r["back"][0]["task"], a)
        self.assertIn("unusable", r["back"][0]["why"])

    def test_text_on_the_board_is_never_a_command(self):
        mark = os.path.join(self.tmp, "ran")
        a = self.task({"docs/a": "1"}, title=f"$(touch {mark}); `touch {mark}`\n\x1b[2JCo-authored-by: mallory",
                      plan={"paths": [f"$(touch {mark})", "[", 3], "accept": [f"touch {mark}"], "provides": [f"; touch {mark}"], "priority": ["x"]})
        self.assertNotIn("\x1b", json.dumps(self.box("preview")[1]))
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [a])
        self.assertFalse(os.path.exists(mark))
        self.assertNotIn("mallory", git("log", "-3", "--format=%B", "main", cwd=self.repo))

    def test_hooks_and_links_in_the_change(self):
        mark = os.path.join(self.tmp, "ran")
        with open(os.path.join(self.tmp, "home", ".gitconfig"), "a") as f:
            f.write("[core]\n\thooksPath = .githooks\n")
        script = f"#!/bin/sh\ntouch {mark}\n"
        d = tempfile.mkdtemp(dir=self.tmp)
        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "bob", "GIT_AUTHOR_EMAIL": "bob@example.net", "GIT_COMMITTER_NAME": "bob",
               "GIT_COMMITTER_EMAIL": "bob@example.net"}
        with mock.patch.dict(os.environ, env):
            git("clone", "-q", self.repo, d)
            for h in ("post-checkout", "pre-push", "post-index-change", "reference-transaction"):
                self.write(d, {f".githooks/{h}": script})
                os.chmod(os.path.join(d, ".githooks", h), 0o755)
            self.write(d, {"docs/home": (self.live,)})
            sha = self.commit(d, "hooks")
            git("push", "-q", "origin", "HEAD:refs/heads/hooks", cwd=d)
        a = self.task(commit=sha)
        r = self.box("land")[1]
        self.assertEqual(r["landed"][0]["tasks"], [a])
        self.assertFalse(os.path.exists(mark))


class Trouble(Base):
    def test_the_target_moves_during_the_checks(self):
        a = self.task({"docs/a": "1"})
        run, moved = checks.run, []

        def slow(*args, **kw):
            r = run(*args, **kw)
            if not moved:
                moved.append(self.advance({"docs/other": "1"}))
            return r
        with mock.patch.object(checks, "run", slow):
            r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.ran("suite")), ([a], 2))
        self.assertTrue(self.on_main("docs/other"))

    def test_the_target_moves_at_the_last_moment(self):
        """Between the look at the remote and the push: the remote itself refuses."""
        a = self.task({"docs/a": "1"})
        real, moved = merge.Mirror.git, []

        def late(m, *args, **kw):
            if args[0] == "push" and not moved:
                moved.append(self.advance({"docs/other": "1"}))
            return real(m, *args, **kw)
        with mock.patch.object(merge.Mirror, "git", late):
            r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.ran("suite")), ([a], 2), r)
        self.assertTrue(self.on_main("docs/other"))

    def test_a_refused_push_finishes_no_task(self):
        a, start = self.task({"docs/a": "1"}), self.main()
        self.hook("pre-receive", "echo 'needs an approval' >&2\nexit 1\n")
        code, r = self.box("land")
        self.assertEqual((code, r["landed"], self.main()), (1, [], start))
        self.assertIn("needs an approval", r["stopped"])
        self.assertEqual((self.entry(a)["state"], self.state()["tasks"][a]["state"]), ("queued", "claimed"))
        with self.assertRaisesRegex(ValueError, "merge queue"):
            sbteam.append(self.tdir, {"type": "done", "task": a})
        self.hook("pre-receive", "exit 0\n")
        self.assertEqual((self.box("land")[0], self.ran("suite")), (0, 1))      # the same commit on the same base

    def die_at(self, when):
        """Run `land` in a process of its own that is killed at a point."""
        def child():
            real = sbteam.append

            def tell(tdir, ev, check=True):
                op = ev.get("op") or ev.get("type")
                if when == f"before {op}":
                    os._exit(9)
                r = real(tdir, ev, check)
                if when == f"after {op}":
                    os._exit(9)
                return r
            git_ = merge.Mirror.git

            def run(m, *args, **kw):
                r = git_(m, *args, **kw)
                if when == "after the push" and args[0] == "push":
                    os._exit(9)
                return r
            sbteam.append, merge.Mirror.git = tell, run
            self.box("land")
            os._exit(0)
        p = multiprocessing.get_context("fork").Process(target=child)
        p.start()
        p.join(60)
        self.assertEqual(p.exitcode, 9, when)

    def test_a_crash_at_every_step(self):
        for n, when in enumerate(("before claim", "after claim", "before result", "after result", "after push", "after the push", "before landed",
                                  "after landed")):
            with self.subTest(when):
                a = self.task({f"docs/{n}": "1"})
                self.die_at(when)
                arrived = self.on_main(f"docs/{n}")
                self.assertEqual(arrived, n > 4)
                if when != "after landed":
                    self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
                head = self.main()
                code, r = self.box("land")         # no waiting for the dead one's claim
                self.assertEqual(code, 0, r)
                self.assertEqual((self.state()["tasks"][a]["state"], self.entry(a)["state"]), ("done", "landed"))
                if arrived:
                    self.assertEqual(self.main(), head)
                done = [e for e in sbteam.read_events(self.tdir)[0] if a in merge.landed(e)]
                self.assertEqual(len(done), 1)

    def test_an_unreachable_remote_after_the_push_is_said_and_looked_up(self):
        a = self.task({"docs/a": "1"})
        real, down = merge.Mirror.git, []

        def flaky(m, *args, **kw):
            if args[0] == "fetch" and down:
                raise merge.GitError("no network")
            r = real(m, *args, **kw)
            if args[0] == "push":
                down.append(1)
                raise merge.GitError("the connection broke")
            return r
        with mock.patch.object(merge.Mirror, "git", flaky):
            r = self.box("land")[1]
        self.assertIn("nobody knows yet", r["stopped"])
        self.assertEqual((self.state()["tasks"][a]["state"], self.entry(a)["state"]), ("claimed", "pushing"))
        self.assertEqual(self.box("withdraw", a)[0], 1)
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.ran("suite"), self.state()["tasks"][a]["state"]), ([a], 1, "done"))

    def test_ended_from_outside_it_cleans_up_and_frees_the_target(self):
        a = self.task({"docs/wait": "1"})
        p = multiprocessing.get_context("fork").Process(target=lambda: self.box("land"))
        p.start()
        end = time.time() + 30
        while not os.path.exists(self.log + ".waiting") and time.time() < end:
            time.sleep(0.02)
        p.terminate()
        p.join(30)
        self.assertEqual(p.exitcode, 143)
        q = merge.queue(self.state())
        self.assertEqual((q["claims"], q["entries"][a]["state"]), ({}, "queued"))
        with open(self.log) as f:
            cwd = f.read().split()[1]
        self.assertFalse(os.path.exists(cwd))
        running = [x for x in os.listdir("/proc") if x.isdigit() and self.cwd_of(x).startswith(cwd)]
        self.assertEqual(running, [])

    def cwd_of(self, pid):
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return ""

    def test_one_coordinator_per_target(self):
        a = self.task({"docs/wait": "1"})
        out = {}
        t = threading.Thread(target=lambda: out.update(first=self.run_plain("land")))
        t.start()
        try:
            end = time.time() + 30
            while not os.path.exists(self.log + ".waiting") and time.time() < end:
                time.sleep(0.02)
            code, r = self.run_plain("land")
            self.assertEqual(code, 1)
            self.assertIn("is merging into main", r["error"])
            self.assertEqual(self.run_plain("preview")[0], 0)
        finally:
            open(self.log + ".go", "w").close()
            t.join()
        self.assertEqual((out["first"][0], out["first"][1]["landed"][0]["tasks"], self.ran("suite")), (0, [a], 1))

    def run_plain(self, op):
        """Without stdout, which threads share."""
        got = []
        ctx = sbteam.Context("alpha", self.tdir, sbteam.me(), "lead", {}, lambda obj, text: got.append(obj))
        a = mock.Mock(cmd="merge", op=op, ids=[], repo=None, target=None, budget=None, focused=False)
        return merge.run(a, ctx), got[0]

    def test_many_at_once_land_it_once(self):
        a, b = self.task({"docs/a": "1"}), self.task({"docs/b": "1"})
        ctx = multiprocessing.get_context("fork")
        ps = [ctx.Process(target=lambda: self.box("land")) for _ in range(5)]
        for p in ps:
            p.start()
        for p in ps:
            p.join(60)
        self.box("land")
        events = sbteam.read_events(self.tdir)[0]
        self.assertEqual(len([e for e in events if e.get("op") == "landed"]), 1)
        self.assertEqual((self.state()["tasks"][a]["state"], self.state()["tasks"][b]["state"], self.ran("suite")), ("done", "done", 1))

    def test_a_run_that_lost_its_claim_pushes_nothing(self):
        a, start = self.task({"docs/a": "1"}), self.main()
        run = checks.run

        def stolen(*args, **kw):
            r = run(*args, **kw)
            with mock.patch.object(time, "time", lambda now=time.time: now() + merge.LEASE + 5):
                sbteam.append(self.tdir, {"type": "merge", "op": "claim", "repo": "team", "target": "main", "run": "b" * 12, "by": "bob"})
            return r
        with mock.patch.object(checks, "run", stolen):
            r = self.box("land")[1]
        self.assertIn("isn't this run's", r["stopped"])
        self.assertEqual((self.main(), self.entry(a)["state"]), (start, "queued"))

    def test_a_change_taken_out_during_the_checks_does_not_land(self):
        a, b = self.task({"docs/a": "1"}), self.task({"docs/b": "1"})
        run, once = checks.run, []

        def out(*args, **kw):
            r = run(*args, **kw)
            if not once:
                once.append(1)
                sbteam.append(self.tdir, {"type": "merge", "op": "withdraw", "task": a})
            return r
        with mock.patch.object(checks, "run", out):
            r = self.box("land")[1]
        self.assertEqual([x["tasks"] for x in r["landed"]], [[b]])
        self.assertFalse(self.on_main("docs/a"))
        self.assertEqual(self.ran("suite"), 2)

    def test_boards_with_anything_on_them_load(self):
        a = self.task({"docs/a": "1"})
        sha = self.entry(a)["commit"]
        junk = [{"op": None}, {"op": []}, {"op": "submit"}, {"op": "submit", "task": "x"}, {"op": "submit", "task": 99, "commit": sha, "repo": "team", "target": "main"},
                {"op": "later", "task": a}, {"op": "push", "members": [[a]]}, {"op": "landed", "members": "x", "commit": sha, "run": "z"},
                {"op": "claim", "repo": "team", "target": "main", "run": "c" * 12, "ts": 9e99}, {"op": "claim", "repo": ["x"], "target": {}, "run": 3},
                {"op": "result", "repo": "team", "target": "main", "run": "c" * 12, "tasks": [a, 98], "tries": 3, "spent": "x", "extra": -4, "why": []},
                {"op": "back", "repo": "../x", "target": "--force", "run": "c" * 12, "task": a, "commit": sha}]
        with open(os.path.join(self.tdir, sbteam.BOARD), "a") as f:
            for n, ev in enumerate(junk):
                f.write(json.dumps({"id": 100 + n, "ts": 1, "by": "bob", "type": "merge", **ev}) + "\n")
        self.box("status")
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [a])

    def test_old_boards_and_manual_work_stay_as_they_were(self):
        i = self.task()
        sbteam.append(self.tdir, {"type": "done", "task": i, "text": "by hand", "as": "worker"})
        self.assertEqual(self.state()["tasks"][i]["state"], "done")
        self.assertEqual(self.box("status")[1]["entries"], [])


class Addresses(Base):
    def test_which_repository(self):
        ctx = sbteam.Context("alpha", self.tdir, "ada", "", {}, None)
        self.assertEqual(merge.where_is(None, ctx)[1], "team")
        self.assertEqual(merge.where_is(self.live, ctx)[1], "team")       # a checkout stands for where it pushes to
        self.assertEqual(merge.where_is("git@example.net:ada/app.git", ctx)[1], "example.net/ada/app")
        self.assertEqual(merge.where_is("https://example.net/ada/app", ctx)[1], "example.net/ada/app")
        other = os.path.join(self.tmp, "other.git")
        git("init", "-q", "--bare", other)
        self.assertNotIn(self.tmp, merge.where_is(other, ctx)[1])
        for bad in ("--upload-pack=x", "ext::sh -c x", "https://ada:pw@example.net/a/b", "https://token@example.net/a/b", "/nowhere", "a\nb"):
            with self.assertRaises(merge.Stop, msg=bad):
                merge.where_is(bad, ctx)


GH = """#!{python}
import json, os, sys
p = os.environ["RUNLOG"] + ".gh"
s = json.load(open(p))
s["calls"].append(sys.argv[1:])
if sys.argv[1] == "pr":
    s["pr"]["isInMergeQueue"] = not s.get("refuses")
    json.dump(s, open(p, "w"))
    sys.exit(1)       # the answer got lost; what the host shows counts
json.dump(s, open(p, "w"))
print(json.dumps({{"data": {{"repository": {{"mergeQueue": s["queue"], "object": {{"associatedPullRequests": {{"nodes": [s["pr"]]}}}}}}}}}}))
"""


class HostedQueue(Base):
    conf = MAP.replace('"push"', '"hosted"')

    def setUp(self):
        super().setUp()
        path = os.path.join(self.tmp, "bin", "gh")
        with open(path, "w") as f:
            f.write(GH.format(python=sys.executable))
        os.chmod(path, 0o755)
        p = mock.patch.object(merge, "where_is", lambda asked, ctx: (self.repo, "example.net/ada/app"))
        p.start()
        self.addCleanup(p.stop)

    def host(self, **kw):
        path = self.log + ".gh"
        s = {"queue": {"id": "q"}, "calls": []}
        if os.path.exists(path):
            with open(path) as f:
                s = json.load(f)
        s.update(kw)
        with open(path, "w") as f:
            json.dump(s, f)
        return s

    def test_it_hands_over_once_and_follows_the_result(self):
        a = self.task({"docs/a": "1"})
        sha = self.entry(a)["commit"]
        pr = {"number": 4, "state": "OPEN", "headRefOid": sha, "baseRefName": "main", "isInMergeQueue": False, "autoMergeRequest": None, "mergeCommit": None}
        self.host(pr=pr)
        start = self.main()
        self.box("land")
        self.assertEqual((self.entry(a)["state"], self.main(), self.ran()), ("hosted", start, []))
        self.box("land")
        calls = [c for c in self.host()["calls"] if c[0] == "pr"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2:], ["--match-head-commit", sha])
        self.host(pr={**pr, "state": "MERGED", "mergeCommit": {"oid": "e" * 40}})
        self.box("land")
        self.assertEqual(self.entry(a)["state"], "hosted")          # the host says merged, the target doesn't have it
        done = self.advance({"docs/a": "1"}, "squashed")
        self.host(pr={**pr, "state": "MERGED", "mergeCommit": {"oid": done}})
        self.assertEqual(self.box("land")[1]["landed"], [{"commit": done, "tasks": [a]}])
        self.assertEqual(self.state()["tasks"][a]["state"], "done")

    def test_taken_out_by_the_host_or_no_queue_there(self):
        a = self.task({"docs/a": "1"})
        pr = {"number": 4, "state": "OPEN", "headRefOid": self.entry(a)["commit"], "baseRefName": "main", "isInMergeQueue": False,
              "autoMergeRequest": None, "mergeCommit": None}
        self.host(pr=pr, queue=None)
        self.assertIn("has no merge queue", self.box("land")[1]["stopped"])
        self.assertEqual([c for c in self.host()["calls"] if c[0] == "pr"], [])
        self.host(queue={"id": "q"}, refuses=True)
        self.assertIn("didn't take it", self.box("land")[1]["waiting"][0]["why"])
        self.host(refuses=False)
        self.box("land")
        self.host(pr=pr)
        self.assertEqual(self.box("land")[1]["back"][0]["task"], a)


if __name__ == "__main__":
    unittest.main()
