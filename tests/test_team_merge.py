"""box team merge: choosing checks, order, batches, landing and what happens when any of it goes wrong.

Real git repositories in a temp folder, made-up checks (a small program on PATH that looks at the files it finds and writes
down that it ran), and stand-ins for the parts that publish and review. Run: python3 -m unittest tests/test_team_merge.py"""

import contextlib
import io
import json
import multiprocessing
import os
import re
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
import sbteamreview  # noqa: E402

MAP = """
version = 1
land = "push"
targets = ["main"]
required = ["suite"]

[checks.suite]
run = ["fake-check", "suite"]
runner = "exit-code"
[checks.ui]
run = ["fake-check", "ui"]
runner = "exit-code"
[checks.api]
run = ["fake-check", "api"]
runner = "exit-code"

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
if "TREEHOUSE_RESULTS" in os.environ:
    with open(os.environ["TREEHOUSE_RESULTS"], "w") as f:
        f.write('{{"passed": %d, "failed": 0}}' % (name + "-none" not in here))
if "slow" in here:
    time.sleep(60)
if "wait" in here:
    open(os.environ["RUNLOG"] + ".waiting", "w").close()
    while not os.path.exists(os.environ["RUNLOG"] + ".go"):
        time.sleep(0.02)
if "messy" in here:
    open("tracked.txt", "w").write("changed by a check")
    os.remove(".git")
for f in here:
    mark = os.environ["RUNLOG"] + "." + f + (os.path.basename(os.environ["HOME"]) if f != "once" else "")
    if f.startswith("once") and not os.path.exists(mark):       # the first time, for each account
        open(mark, "w").close()
        sys.exit(1)
if name + "-none" in here:
    sys.exit(5)
if "left" in here and "right" in here or name + "-fails" in here or any(f.startswith("bad") for f in here):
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
                         ('["main"]', "[]"), ('["main"]', '["../x"]'), ('runner = "exit-code"', ""), ('runner = "exit-code"', 'runner = "bash"'),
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

    def test_the_project_s_order_is_the_only_one(self):
        conf = checks.parse((MAP.replace("version = 1", 'version = 1\nfirst = ["build"]') .replace("[checks.suite]", '[checks.build]\nrun = ["make"]\nrunner = '
                                                                                                  '"exit-code"\n[checks.suite]')).encode())
        for paths in (["ui/a.js", "api/a"], ["api/a", "ui/a.js"]):
            self.assertEqual(checks.select(conf, [(p, "") for p in paths])["checks"], ["build", "ui", "api", "suite"])
        self.assertEqual(checks.select(conf, [("docs/a", "")], (), ["api"])["checks"], ["build", "api", "suite"])

    def test_two_names_for_one_command(self):
        same = MAP.replace('["fake-check", "ui"]', '["fake-check", "api"]')
        with self.assertRaisesRegex(checks.BadMap, "'ui' and 'api' stand for the same command"):
            checks.parse(same.encode())
        with self.assertRaisesRegex(checks.BadMap, "the same command"):         # another limit or runner makes it no other command
            checks.parse(same.replace("[checks.ui]", "[checks.ui]\ntimeout = 5").encode())
        checks.parse(same.replace("[checks.ui]", '[checks.ui]\ndir = "ui"').encode())


def nodes():
    """{version: program} of every Node here that the reporter reads."""
    out, names = {}, re.compile(r"node(?:js)?(?:-?\d+)?")
    more = [p for p in os.environ.get("TREEHOUSE_TEST_NODES", "").split(":") if p]
    for d in dict.fromkeys(os.environ.get("PATH", "").split(":")):
        with contextlib.suppress(OSError):
            more += [os.path.join(d, n) for n in os.listdir(d) if names.fullmatch(n)]
    for p in more:
        with contextlib.suppress(OSError):
            v = subprocess.run([p, "--version"], capture_output=True, text=True).stdout.strip().removeprefix("v")
            if re.fullmatch(r"\d+\.\d+\.\d+", v) and tuple(map(int, v.split(".")[:2])) >= (18, 17) and not v.startswith("19."):
                out.setdefault(v, p)
    return out


NODES = nodes()


class Verdicts(unittest.TestCase):
    def said(self, runner, run, files, **more):
        """(outcome, why) of a real check on a folder with these files."""
        limit = shutil.which("timeout")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(checks.shutil, "which", {"timeout": limit}.get):
            tree = os.path.join(d, "tree")
            for path, text in files.items():
                os.makedirs(os.path.dirname(os.path.join(tree, path)), exist_ok=True)
                with open(os.path.join(tree, path), "w") as f:
                    f.write(text)
            r = checks.run("x", {"run": run, "runner": runner, "dir": ".", "timeout": 100, **more}, tree, os.path.join(d, "log"))
            with open(os.path.join(d, "log")) as f:
                self.log = f.read()
            return r["outcome"], r["why"]

    def table(self, runner, run, rows):
        for files, args, want in rows:
            with self.subTest(files=files, args=args):
                said = self.said(runner, [*run, *args], files)[0]
                self.assertEqual(said, want, self.log)

    def test_unittest(self):
        head = "import unittest\nclass T(unittest.TestCase):\n"
        self.table("unittest", [sys.executable, "-m", "unittest"], [
            ({"test_a.py": head + "    def test(self): pass\n"}, [], "passed"),
            ({"tests/test_a.py": "import mine\n" + head + "    def test(self): self.assertEqual(mine.X, 1)\n", "mine.py": "X = 1\n"},
             ["discover", "-s", "tests"], "passed"),
            ({"test_a.py": head + "    def test(self):\n        for i in 1, 2:\n            with self.subTest(i): pass\n"}, [], "passed"),
            ({"test_a.py": head + "    def test(self): self.fail()\n"}, [], "failed"),
            ({"test_a.py": head + "    @unittest.expectedFailure\n    def test(self): self.fail()\n"}, [], "failed"),
            ({"test_a.py": head + "    @unittest.skip('later')\n    def test(self): pass\n"}, [], "failed"),
            ({"test_a.py": head + "    def test(self):\n        with self.subTest(1): self.skipTest('later')\n"}, [], "failed"),
            ({"test_a.py": head + "    def test(self): print('Ran 5 tests in 0.1s', 'OK')\n    test = unittest.skip('x')(test)\n"}, [], "failed"),
            ({"test_a.py": "import os\nos._exit(0)\n"}, [], "failed"), ({"a.txt": ""}, [], "failed")])

    @unittest.skipUnless(shutil.which("pytest") and not subprocess.run(["pytest", "--version"], capture_output=True).returncode
                         or shutil.which("uv") and not subprocess.run(["uv", "run", "-q", "--no-project", "--with", "pytest", "pytest", "--version"],
                                                                      capture_output=True).returncode, "no pytest here")
    def test_pytest(self):
        run = ["pytest"] if not subprocess.run(["pytest", "--version"], capture_output=True).returncode else \
            ["uv", "run", "-q", "--no-project", "--with", "pytest", "pytest"]
        self.table("pytest", run, [
            ({"test_a.py": "def test(): pass\n"}, ["-q", "-q"], "passed"),
            ({"test_a.py": "import pytest\n@pytest.mark.xfail\ndef test(): assert 0\n"}, [], "failed"),
            ({"test_a.py": "import pytest\n@pytest.mark.xfail\ndef test(): pass\n"}, [], "failed"),
            ({"test_a.py": "import pytest\n@pytest.mark.xfail\ndef test(): pass\ndef test_b(): pass\n"}, [], "passed"),
            ({"test_a.py": "import mine\ndef test(): assert mine.X\n", "mine.py": "X = 1\n", "pytest.ini": "[pytest]\npythonpath = .\n"}, [], "passed"),
            ({"test_a.py": "def test(): pass\n", "test_b.py": "import nothing_there\n"}, ["--continue-on-collection-errors"], "failed"),
            ({"test_a.py": "import os, subprocess, sys\ndef test(): pass\ndef test_in():\n    open('test_in.txt', 'w').write('def test(): assert 0')\n"
              "    subprocess.run([sys.executable, '-m', 'pytest', 'test_in.txt'])\n"}, [], "passed"),
            ({"test_a.py": "import pytest\ndef test(): pytest.skip()\n"}, [], "failed"),
            ({"test_a.py": "def test(): pass\n"}, ["-k", "nothing"], "failed"), ({"test_a.py": "def test(): assert 0\n"}, [], "failed")])

    @unittest.skipUnless(NODES, "no Node here")
    def test_node(self):
        """With every Node there is on this machine; TREEHOUSE_TEST_NODES=/a/node:/b/node adds more."""
        t = 'const {test, describe} = require("node:test");\n'
        for version, node in NODES.items():
            with self.subTest(node=version):
                self.table("node", [node, "--test"], [
                    ({"a.test.js": t + 'test("adds", () => {})'}, [], "passed"),
                    ({"a.test.js": 'require("node:test")("adds", () => {})'}, [], "passed"),
                    ({"a.test.js": t + 'test("fetches file.js", () => {})'}, [], "passed"),
                    ({"a.test.js": t + 'test("a.test.js", () => {}); test(__filename, () => {})'}, [], "passed"),
                    ({"a.test.js": t + 'test("p", async t => { await t.test("in", () => {}) })'}, [], "passed"),
                    ({"a.test.js": "\n", "b.test.js": t + 'test("adds", () => {})'}, [], "passed"),
                    ({"a.test.js": t + 'test("p", async t => { await t.test("in", {skip: true}, () => {}) })'}, [], "failed"),
                    ({"a.test.js": t + 'test("a", {todo: true}, () => {})'}, [], "failed"),
                    ({"a.test.js": t + 'describe("nothing", () => {})'}, [], "failed"),
                    ({"a.test.js": t + 'test("a", () => { throw 1 })'}, [], "failed"),
                    ({"a.test.js": "\n"}, [], "failed"), ({"checks/plain": "\n"}, ["checks/plain"], "failed")])

    @unittest.skipUnless(NODES, "no Node here")
    def test_what_other_versions_of_node_report(self):
        """Events written down from real ones, given to the reporter: so each version is checked wherever this runs."""
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "team_node_events.json")) as f:
            rows = json.load(f)
        self.assertEqual(len({x["node"].split(".")[0] for x in rows}), 7)
        script = ("import {readFileSync} from 'node:fs'; const {default: results} = await import(process.argv[1]);\n"
                  "for (const row of JSON.parse(readFileSync(process.argv[2]))) for await (const x of results(row.events)) console.log(x);")
        r = subprocess.run([next(iter(NODES.values())), "--input-type=module", "-e", script, "file://" + os.path.join(checks.HERE, "sbteamnode.mjs"),
                            os.path.join(here, "team_node_events.json")], capture_output=True, text=True)
        self.assertEqual([(x["node"], x["file"], json.loads(y)["passed"]) for x, y in zip(rows, r.stdout.splitlines(), strict=True)],
                         [(x["node"], x["file"], x["passed"]) for x in rows], r.stderr)

    @unittest.skipUnless(shutil.which("go"), "no Go here")
    def test_go(self):
        mod, head = {"go.mod": "module x\ngo 1.21\n"}, 'package x\nimport "testing"\n'
        one = {**mod, "a_test.go": head + 'func TestA(t *testing.T) { t.Run("one", func(t *testing.T) {}) }\n'}
        self.table("go", ["go", "test"], [
            (one, ["./..."], "passed"), (one, ["-run", "TestA/none", "./..."], "failed"), (one, ["-v", "-run", "TestA/none", "./..."], "failed"), (one, ["-v", "./..."], "passed"), (one, ["-run", "Nope", "./..."], "failed"),
            ({**mod, "a_test.go": head + 'func TestA(t *testing.T) { t.Run("one", func(t *testing.T) { t.Skip() }) }\n'}, ["./..."], "failed"),
            ({**mod, "a_test.go": head + "func TestA(t *testing.T) { t.Fatal() }\n"}, ["./..."], "failed"),
            ({**mod, "a.go": "package x\n"}, ["./..."], "failed")])
        self.assertIn("no test files", self.log)            # people still get something to read

    def test_jest_and_vitest_s_results(self):
        """Neither is installed here: a stand-in writes the format both document."""
        write = "import json, sys\nf = [a.split('=')[1] for a in sys.argv if a.startswith('--output')][0]\njson.dump({'success': True, 'testResults': [{'status': 'passed', 'assertionResults': "
        for runner in ("jest", "vitest"):          # "focused", "pending": words Jest really uses for a file with skipped tests
            for words, want in ((["passed", "pending"], "passed"), (["pending", "todo", "skipped", "disabled"], "failed"), ([], "failed"),
                                (["passed", "failed"], "failed")):
                text = write + repr([{"status": w} for w in words]) + "}]}, open(f, 'w'))\n"
                self.assertEqual(self.said(runner, [sys.executable, "it.py"], {"it.py": text})[0], want, (runner, words))

    def test_a_suite_that_failed_as_a_whole(self):
        write = "import json, sys\nf = [a.split('=')[1] for a in sys.argv if a.startswith('--output')][0]\njson.dump(%r, open(f, 'w'))\n"
        good = {"status": "passed", "assertionResults": [{"status": "passed"}]}
        for runner in ("jest", "vitest"):
            for d in ({"success": True, "testResults": [good, {"status": "failed", "assertionResults": []}]}, {"success": False, "testResults": [good]},
                      {"testResults": [good]}, {"success": True, "testResults": [
                          {"status": "passed", "assertionResults": [{"status": "passed", "failing": True}]}]}):
                self.assertEqual(self.said(runner, [sys.executable, "it.py"], {"it.py": write % d})[0], "failed", d)

    def test_what_a_program_prints_is_no_result(self):
        loud = "print('===== 3 passed in 0.1s =====')\n"
        self.assertEqual(self.said("pytest", [sys.executable, "it.py"], {"it.py": loud}), ("failed", "it left no results that can be read"))
        self.assertEqual(self.said("exit-code", [sys.executable, "it.py"], {"it.py": loud})[0], "passed")
        for mess in ("import os; os.mkfifo(os.environ['TREEHOUSE_RESULTS'])", "import os; os.symlink('/etc/passwd', os.environ['TREEHOUSE_RESULTS'])",
                     "import os; open(os.environ['TREEHOUSE_RESULTS'], 'w').write('{')"):
            self.assertEqual(self.said("pytest", [sys.executable, "it.py"], {"it.py": mess})[0], "failed", mess)

    def test_exit_codes(self):
        for code, log, want in ((0, "", "passed"), (5, "", "failed"), (124, "", "failed"), (-9, "", "failed"),
                                (143, "[treehouse] this job was stopped because it reached its own memory limit (4G).", "stopped")):
            self.assertEqual(checks.judge("exit-code", code, log, "")[0], want, code)

    def test_a_runner_has_to_be_started_by_the_check_itself(self):
        for runner, run in (("go", '["make", "test"]'), ("node", '["npm", "test"]'), ("unittest", '["./run-tests"]'), ("cargo", '["cargo", "test"]')):
            with self.assertRaises(checks.BadMap, msg=runner):
                checks.parse(MAP.replace('["fake-check", "ui"]\nrunner = "exit-code"', f'{run}\nrunner = "{runner}"').encode())

    def test_a_time_limit_ends_the_check_and_what_it_started(self):
        limit = shutil.which("timeout")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(checks.shutil, "which", {"timeout": limit}.get):
            c = {"run": ["sh", "-c", "sleep 300 & echo $! > pid; wait"], "runner": "exit-code", "dir": ".", "timeout": 1}
            r = checks.run("x", c, d, os.path.join(d, "log"))
            self.assertEqual((r["outcome"], r["why"]), ("failed", "it took longer than its time limit"))
            with open(os.path.join(d, "pid")) as f:
                pid = f.read().strip()
            time.sleep(0.1)
            with contextlib.suppress(OSError), open(f"/proc/{pid}/stat") as f:
                self.assertIn(") Z", f.read())

    def test_checks_stay_on_this_machine(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": "/somewhere", "TREEHOUSE_ROUTE": ""}):
            env = checks.environment()
        self.assertEqual((env["TREEHOUSE_ROUTE"], env["TREEHOUSE_HEAVY_HERE"], "GIT_DIR" in env), ("local", "1", False))
        with self.assertRaises(checks.BadMap):
            checks.parse(MAP.replace("[checks.ui]", "[checks.ui]\nportable = true").encode())

    def test_a_folder_that_is_a_link_is_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            os.symlink("/", os.path.join(d, "ui"))
            c = {"run": ["true"], "runner": "exit-code", "dir": "ui", "timeout": 5}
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
        self.judge()

    def judge(self):
        """The review's verdict is a line on the board here. RealParts goes through the real review."""
        def fold(state, ev):
            if ev["type"] == "decision" and ev["text"].startswith("verdict "):
                _, i, said = ev["text"].split()
                state["tasks"][int(i)]["said"] = said
        for name, fn in (("fold", fold), ("check", lambda state, ev: None), ("needed", lambda k: "said" in k),
                         ("verdict", lambda k, build, test="": k.get("said", "not-needed"))):
            p = mock.patch.object(sbteamreview, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def verdict(self, i, said):
        sbteam.append(self.tdir, {"type": "decision", "text": f"verdict {i} {said}"})

    def plan(self, i, **fields):
        """Also plans the command would refuse: anybody can write the line."""
        sbteam.append(self.tdir, {"type": "update", "task": i, "set": fields}, check=False)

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
        if plan:
            self.plan(i, **plan)
        if files is not None or commit:
            self.publish(i, commit or self.worker(files, on), stage)
            if submit:
                code, r = self.box("submit", i)
                self.assertEqual(code, 0, r)
        return i

    def publish(self, i, commit, stage="build"):
        """Through the real attempts. A second commit first ends the one before as failed."""
        k = self.state()["tasks"][i]
        a, who = sbteamattempt.current(k, stage), {"build": "worker", "test": "tester"}[stage]
        ev = {"type": "attempt", "task": i, "stage": stage, "as": who}
        if not a:
            sbteam.append(self.tdir, {**ev, "op": "start", "launch": f"{stage}-{i}", "base": self.main()})
        elif a["state"] == "published":
            sbteam.append(self.tdir, {**ev, "op": "fail", "gen": a["gen"], "commit": a["commit"]})
        sbteam.append(self.tdir, {**ev, "op": "publish", "gen": a["gen"] if a else 1, "commit": commit})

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

    def test_preview_and_check_push_nothing(self):
        a, start = self.task({"ui/app.js": "x"}), self.main()
        size = os.path.getsize(os.path.join(self.tdir, sbteam.BOARD))
        r = self.box("preview")[1]
        self.assertEqual(([b["task"] for b in r["batch"]], [c["check"] for c in r["checks"]], r["widened"]), ([a], ["ui", "suite"], []))
        self.assertEqual((self.ran(), size), ([], os.path.getsize(os.path.join(self.tdir, sbteam.BOARD))))
        self.assertEqual(self.box("check")[1]["passed"][0]["tasks"], [a])
        self.assertEqual((self.main(), self.state()["tasks"][a]["state"]), (start, "claimed"))

    def test_a_good_result_is_not_kept(self):
        self.task({"ui/app.js": "x"})
        for op, runs in (("check", 1), ("check", 2), ("land", 3)):
            self.assertEqual((self.box(op)[0], self.ran("suite"), self.ran("ui")), (0, runs, runs))

    def test_a_pass_that_somebody_wrote_on_the_board_is_not_believed(self):
        a = self.task({"bad": "x"})
        c = self.entry(a)["commit"]
        with open(os.path.join(self.tdir, sbteam.BOARD), "a") as f:
            f.write(json.dumps({"id": 90, "ts": time.time(), "by": "bob", "type": "merge", "op": "result", "repo": "team:alpha", "target": "main",
                                "run": "a" * 12, "tasks": [a], "outcome": "passed", "commit": c}) + "\n")
            f.write(json.dumps({"id": 91, "ts": time.time(), "by": "bob", "type": "merge", "op": "push", "repo": "team:alpha", "target": "main",
                                "run": "a" * 12, "commit": self.main(), "base": self.main(), "members": [[a, c, ""]]}) + "\n")
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]), r)

    def test_a_stacked_pair_lands_in_order(self):
        first = self.worker({"api/a.py": "1"})
        second = self.worker({"api/b.py": "2"}, on=first)
        child = self.task(commit=second, submit=False)
        parent = self.task(commit=first, submit=False)
        self.plan(child, parent=parent, needs=[parent])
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
        child = self.task(commit=self.worker({"api/b.py": "2"}, on=first), plan={"needs": [parent]})
        self.publish(parent, self.worker({"api/a.py": "one"}))        # made anew, not on top of the old one
        self.box("submit", parent)
        r = self.box("land")[1]
        self.assertEqual(r["landed"][0]["tasks"], [parent])
        self.assertEqual(self.entry(child)["state"], "queued")
        self.assertIn("submit it again", r["waiting"][0]["why"])
        self.assertIn("older or returned version", self.box("land")[1]["waiting"][0]["why"])      # also once the parent is done

    def test_needs_priority_and_a_task_that_only_groups(self):
        group = self.task()
        a = self.task({"docs/a": "1"}, plan={"parent": group})
        b = self.task({"docs/b": "1"}, plan={"priority": "urgent"})
        c = self.task({"docs/c": "1"}, plan={"needs": [a]})
        d = self.task({"docs/d": "1"}, plan={"needs": [group]})
        e = self.task({"docs/e": "1"})
        self.plan(e, needs=[999])
        r = self.box("preview")[1]
        self.assertEqual([x["task"] for x in r["batch"]], [b, a, c])
        self.assertEqual({w["task"] for w in r["waiting"]}, {d, e})

    def test_changes_that_wait_for_each_other_are_shown(self):
        a, b = self.task({"docs/a": "1"}), self.task({"docs/b": "1"})
        self.plan(a, needs=[b])
        self.plan(b, needs=[a])
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [w["task"] for w in r["waiting"]]), ([], [a, b]))
        self.assertIn("wait for each other", r["waiting"][0]["why"])

    def test_a_file_the_task_did_not_announce_widens(self):
        a = self.task({"ui/app.js": "x", "api/x.py": "y"}, plan={"paths": ["ui/*.js"]})
        r = self.box("preview", a)[1]
        self.assertIn("api/x.py", r["widened"][0])
        self.assertEqual(sorted(c["check"] for c in r["checks"]), ["api", "suite", "ui"])
        self.plan(a, paths=["ui", "api/**"])
        self.assertEqual(self.box("preview", a)[1]["widened"], [])

    def test_a_rename_and_a_removal_count_with_the_old_path(self):
        self.advance({"api/old.py": "same text\n" * 9})
        self.task({"api/old.py": None, "docs/new.py": "same text\n" * 9})
        self.assertIn("api", [c["check"] for c in self.box("preview")[1]["checks"]])

    def test_independent_tests_land_with_the_change(self):
        a = self.task({"api/x.py": "1"}, submit=False)
        self.publish(a, self.worker({"api/test_x.py": "1"}), "test")
        self.verdict(a, "waiting")
        self.assertEqual(self.box("submit", a)[0], 1)
        self.verdict(a, "passed")
        self.box("submit", a)
        self.assertEqual(self.box("land")[0], 0)
        self.assertTrue(self.on_main("api/x.py") and self.on_main("api/test_x.py"))

    def test_new_commit_new_tests_or_a_new_verdict_hold_a_queued_change(self):
        a = self.task({"api/x.py": "1"})
        self.verdict(a, "failed")
        self.assertIn("review failed", self.box("land")[1]["waiting"][0]["why"])
        self.verdict(a, "passed")
        self.publish(a, self.worker({"api/test_x.py": "1"}), "test")
        self.assertIn("tests changed", self.box("land")[1]["waiting"][0]["why"])
        self.publish(a, self.worker({"api/x.py": "2"}))
        self.assertIn("newer commit", self.box("land")[1]["waiting"][0]["why"])
        self.assertEqual(self.ran(), [])

    def test_already_on_the_target(self):
        """Merged by hand: the queue still checks what is there, and pushes nothing."""
        sha = self.worker({"docs/a": "1"})
        a = self.task(commit=sha, submit=False)
        git("update-ref", "refs/heads/main", sha, cwd=self.repo)
        self.box("submit", a)
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0], self.main()), ({"commit": sha, "tasks": [a]}, sha), r)
        self.assertEqual(sorted(self.ran()), ["api", "suite", "ui"])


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

    def test_new_files_stay_where_they_were_put(self):
        """One file goes and another with the same text comes: to git that can look like a folder with a new name."""
        self.advance({"docs/old": "same\n"})
        b = self.task({"docs/b": "1"})
        self.box("land", self.task({"docs/old": None, "api/a": "same\n"}))
        r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], self.on_main("docs/b")), ([[b]], True), r)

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
        m = merge.Mirror(ctx, self.repo, "team:alpha")
        p = merge.arrange(state, m, checks.parse(self.conf.encode()), "team:alpha main", self.main())
        self.assertEqual((len(p["batch"]), len(p["later"])), (8, 8))
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.ran("suite")), (ids, 1))

    def test_a_check_that_passes_the_second_time_is_held_and_both_results_stay(self):
        a = self.task({"docs/once": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["back"], self.ran("suite")), ([], [], 2))
        self.assertIn("then passed on these exact files", r["stopped"])
        run = self.box("status")[1]["runs"][-1]
        self.assertEqual((run["outcome"], [t["outcome"] for t in run["tries"]]), ("flaky", ["failed", "passed"]))
        self.assertIn("passed", self.entry(a)["why"])

    def test_the_budget_ends_a_search_and_blames_nobody(self):
        ids = [self.task({f"docs/bad{n}": "1"}) for n in range(4)]
        r = self.box("land", "--budget", 2)[1]
        self.assertEqual((r["landed"], r["back"], r["runs"], len(r["waiting"])), ([], [], 2, 4))
        self.assertIn("limit of test runs", r["stopped"])
        # the next command goes on where that one ended: what failed is known
        self.assertEqual(self.box("land", "--budget", 1)[1]["back"][0]["task"], ids[0])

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
    conf = MAP.replace('run = ["fake-check", "ui"]\nrunner = "exit-code"', 'run = ["fake-check", "ui"]\nrunner = "pytest"').replace(
        'run = ["fake-check", "suite"]\nrunner = "exit-code"', 'run = ["fake-check", "suite"]\nrunner = "pytest"')

    def test_a_chosen_check_without_tests_never_passes(self):
        a = self.task({"ui/ui-none": "1", "ui/app.js": "1"}, plan={"paths": ["ui/**"]})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]))
        self.advance({"ui/ui-none": "1"})
        b = self.task({"ui/b.js": "1"})
        r = self.box("land")[1]                  # there are none without the change either: that is for the project to put right
        self.assertEqual((r["landed"], r["back"], self.entry(b)["state"]), ([], [], "queued"))
        self.assertIn("main itself fails the check ui", r["stopped"])

    def test_the_required_check_without_tests_never_passes(self):
        a = self.task({"docs/suite-none": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]))
        self.assertIn("exit code 5", r["back"][0]["why"])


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
        easy = MAP.replace('"fake-check"', '"true"')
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
        with self.assertRaisesRegex(ValueError, "managed work|merge queue"):
            sbteam.append(self.tdir, {"type": "done", "task": a})
        self.hook("pre-receive", "exit 0\n")
        self.assertEqual((self.box("land")[0], self.ran("suite")), (0, 2))

    def die_at(self, when, *args):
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
            self.box("land", *args)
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
                sbteam.append(self.tdir, {"type": "merge", "op": "claim", "repo": "team:alpha", "target": "main", "run": "b" * 12, "by": "bob"})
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
        junk = [{"op": None}, {"op": []}, {"op": "submit"}, {"op": "submit", "task": "x"}, {"op": "submit", "task": 99, "commit": sha, "repo": "team:alpha", "target": "main"},
                {"op": "later", "task": a}, {"op": "push", "members": [[a]]}, {"op": "landed", "members": "x", "commit": sha, "run": "z"},
                {"op": "claim", "repo": "team:alpha", "target": "main", "run": "c" * 12, "ts": 9e99}, {"op": "claim", "repo": ["x"], "target": {}, "run": 3},
                {"op": "result", "repo": "team:alpha", "target": "main", "run": "c" * 12, "tasks": [a, 98], "tries": 3, "spent": "x", "extra": -4, "why": []},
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
        self.assertEqual(merge.where_is(None, ctx)[1], "team:alpha")
        self.assertEqual(merge.where_is(self.live, ctx)[1], "team:alpha")       # a checkout stands for where it pushes to
        self.assertEqual(merge.where_is("git@example.net:ada/app.git", ctx)[1], "example.net/ada/app")
        self.assertEqual(merge.where_is("https://example.net/ada/app", ctx)[1], "example.net/ada/app")
        other = os.path.join(self.tmp, "other.git")
        git("init", "-q", "--bare", other)
        self.assertNotIn(self.tmp, merge.where_is(other, ctx)[1])
        for bad in ("--upload-pack=x", "ext::sh -c x", "https://ada:pw@example.net/a/b", "https://token@example.net/a/b", "/nowhere", "a\nb"):
            with self.assertRaises(merge.Stop, msg=bad):
                merge.where_is(bad, ctx)


def during(fn):
    """Do something once, right after the first check of a run."""
    run, once = checks.run, []

    def wrapped(*args, **kw):
        r = run(*args, **kw)
        if not once:
            once.append(1)
            fn()
        return r
    return mock.patch.object(checks, "run", wrapped)


class WhatWasJudged(Base):
    """What lands is what was judged, with everything it brings along."""

    def test_another_commit_submitted_during_the_checks(self):
        a, old = self.task({"docs/a": "1"}), None
        old = self.entry(a)["commit"]
        new = self.worker({"docs/bad": "1"})

        def replace():
            self.publish(a, new)
            self.box("submit", a)
        with during(replace):
            r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]]), ([], [a]), r)
        self.assertFalse(self.on_main("docs/a") or self.on_main("docs/bad"))
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        self.assertNotEqual(old, self.entry(a)["commit"])

    def test_rejected_work_does_not_come_in_through_another_task(self):
        no = self.worker({"api/no.py": "1"})
        rejected = self.task(commit=no, submit=False)
        self.verdict(rejected, "failed")
        same = self.task(commit=no)
        a = self.task({"api/x.py": "1"}, submit=False)
        self.publish(a, self.worker({"api/test_x.py": "1"}, on=no), "test")
        self.box("submit", a)
        r = self.box("land")[1]
        self.assertEqual(r["landed"], [])
        self.assertEqual({w["task"]: w["why"].split(" of ")[0].split(" as ")[0] for w in r["waiting"]},
                         {same: "it has the same commit", a: "it holds the work"}, r)
        self.publish(rejected, self.worker({"api/no.py": "2"}))        # replaced, and still in the history of the others
        self.verdict(rejected, "passed")
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [w["task"] for w in r["waiting"]]), ([], [same, a]), r)

    def test_old_tests_bring_no_old_build(self):
        first = self.worker({"api/x.py": "1"})
        a = self.task(commit=first, submit=False)
        self.publish(a, self.worker({"api/x.py": "2"}))
        self.publish(a, self.worker({"api/test_x.py": "1"}, on=first), "test")
        self.box("submit", a)
        self.assertIn("older version of its build", self.box("land")[1]["waiting"][0]["why"])

    def test_another_task_takes_up_the_same_commit_during_the_checks(self):
        sha = self.worker({"docs/a": "1"})
        self.task(commit=sha)
        other = self.task()

        def take_up():
            self.publish(other, sha)
            sbteam.append(self.tdir, {"type": "attempt", "op": "start", "task": other, "stage": "test", "launch": "t", "base": self.main(), "as": "tester"})
        with during(take_up):
            r = self.box("land")[1]
        self.assertEqual((r["landed"], self.on_main("docs/a")), ([], False))
        self.assertIn(f"work of task #{other} came to be", " ".join(r["notes"]))
        self.assertIn(f"same commit as task #{other}", r["waiting"][0]["why"])

    def test_an_interface_nobody_provides_holds(self):
        a = self.task({"docs/a": "1"}, plan={"requires": ["login"]})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [w["task"] for w in r["waiting"]]), ([], [a]))
        self.assertIn("login", r["waiting"][0]["why"])
        p = self.task({"docs/p": "1"}, plan={"provides": ["login"]})
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [p, a])

    def test_a_dependency_added_during_the_checks(self):
        a, need = self.task({"docs/a": "1"}), self.task()
        with during(lambda: self.plan(a, needs=[need])):
            r = self.box("land")[1]
        self.assertEqual((r["landed"], self.on_main("docs/a")), ([], False))
        self.assertIn(f"#{need}", r["waiting"][0]["why"])

    def test_a_prerequisite_that_was_taken_off_the_target_again(self):
        start = self.main()
        a = self.task({"docs/a": "1"})
        self.box("land")
        git("update-ref", "refs/heads/main", start, cwd=self.repo)
        b = self.task({"docs/b": "1"}, plan={"needs": [a]})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["waiting"][0]["task"]), ([], b))
        self.assertIn("isn't on the target", r["waiting"][0]["why"])

    def test_a_target_set_back_during_the_checks(self):
        """The change then brings somebody else's commit along, which it never announced."""
        start = self.main()
        self.advance({"docs/api-fails": "1"})
        a = self.task({"docs/a": "1"}, plan={"paths": ["docs/a"]})
        with during(lambda: git("update-ref", "refs/heads/main", start, cwd=self.repo)):
            r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]], self.on_main("docs/a")), ([], [a], False), r)

    def test_after_a_split_the_project_decides_again(self):
        a = self.task({checks.FILE: MAP.replace('land = "push"', "")})
        b, c = self.task({"docs/bad": "1"}), self.task({"docs/c": "1"})
        code, r = self.box("land")
        self.assertEqual((code, [x["tasks"] for x in r["landed"]], self.on_main("docs/c")), (1, [[a]], False), r)
        self.assertIn("doesn't let the queue land", r["stopped"])
        self.assertEqual((self.entry(b)["state"], self.entry(c)["state"]), ("queued", "queued"))

    def test_after_a_split_the_new_checks_count(self):
        strict = MAP.replace("[checks.suite]\nrun = [\"fake-check\", \"suite\"]", "[checks.suite]\nrun = [\"false\"]")
        self.assertNotEqual(strict, MAP)
        self.task({checks.FILE: strict})
        self.task({"docs/bad": "1"})
        c = self.task({"docs/c": "1"})
        r = self.box("land")[1]
        self.assertEqual((len(r["landed"]), self.on_main("docs/c"), self.entry(c)["state"]), (1, False, "queued"), r)
        self.assertIn("main itself fails", r["stopped"])

    def test_a_flaky_candidate_is_not_asked_again_until_it_passes(self):
        a = self.task({"docs/once": "1"})
        self.box("land")
        r = self.box("land")[1]
        self.assertEqual((r["landed"], self.ran("suite"), self.on_main("docs/once")), ([], 2, False))
        self.assertIn("these exact files", r["stopped"])
        self.box("withdraw", a)
        self.box("submit", a)
        self.assertEqual((self.box("land")[1]["landed"], self.ran("suite")), ([], 2))


def at_the_push(fn):
    """Do something once, between the board's permission and git's push."""
    real, once = merge.Mirror.git, []

    def git_(m, *args, **kw):
        if args[0] == "push" and not once:
            once.append(1)
            fn()
        return real(m, *args, **kw)
    return mock.patch.object(merge.Mirror, "git", git_)


class UnderWay(Base):
    """Once a push may go, what it rests on stays as it was."""

    def test_the_board_refuses_changes_meanwhile(self):
        a, need, said = self.task({"docs/a": "1"}), self.task(), []
        sha = self.entry(a)["commit"]

        def change():
            for i in [a]:
                k = {"type": "attempt", "task": i, "stage": "build", "as": "worker", "gen": 1}
                for ev in ({**k, "op": "fail", "commit": sha}, {**k, "op": "start", "stage": "test", "launch": f"new-{i}", "base": sha},
                           {"type": "review", "task": i, "op": "want"}, {"type": "update", "task": i, "set": {"needs": [need]}},
                           {"type": "done", "task": i, "resolution": "cancelled", "gen": 1, "stage": "build", "reason": "No need."}):
                    with self.assertRaisesRegex(ValueError, "under way|withdraw", msg=ev):
                        sbteam.append(self.tdir, dict(ev))
                    said.append(1)
        with at_the_push(change):
            r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], len(said)), ([a], 5))

    def test_a_replacement_that_got_onto_the_board_all_the_same(self):
        a = self.task({"docs/a": "1"})
        old, new = self.entry(a)["commit"], self.worker({"docs/a": "2"})

        def by_hand():
            for ev in ({"op": "fail", "commit": old}, {"op": "publish", "commit": new}):
                sbteam.append(self.tdir, {"type": "attempt", "task": a, "stage": "build", "gen": 1, "as": "worker", **ev}, check=False)
        with at_the_push(by_hand):
            r = self.box("land")[1]
        self.assertEqual((self.on_main("docs/a"), r["landed"][0]["tasks"]), (True, []))
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        self.assertIn("newer commit was published", self.entry(a)["why"])
        self.assertIn(f"Task #{a} isn't done", " ".join(r["notes"]))

    def test_a_review_somebody_asked_for_by_hand(self):
        a = self.task({"docs/a": "1"})
        with at_the_push(lambda: self.verdict(a, "waiting")):
            self.box("land")
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        self.verdict(a, "passed")
        self.box("submit", a)
        self.assertEqual((self.box("land")[0], self.state()["tasks"][a]["state"]), (0, "done"))


class OneTaskPerCommit(Base):
    def cancel(self, i):
        self.box("withdraw", i)
        sbteam.append(self.tdir, {"type": "done", "task": i, "stage": "build", "gen": 1, "as": "worker", "resolution": "cancelled", "reason": "Twice."})

    def test_the_same_build_under_two_tasks_waits_until_one_is_gone(self):
        sha = self.worker({"api/x.py": "1"})
        first = self.task(commit=sha, submit=False)
        self.publish(first, self.worker({"api/test_x.py": "1"}), "test")
        self.box("submit", first)
        a = self.task(commit=sha)
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [w["task"] for w in r["waiting"]]), ([], [first, a]))
        self.assertIn(f"same commit as task #{first}", r["waiting"][1]["why"])
        self.plan(a, needs=[first])                  # an order doesn't make it two commits
        self.assertEqual(self.box("land")[1]["landed"], [])
        self.cancel(a)
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [first])
        self.assertTrue(self.on_main("api/test_x.py"))

    def test_a_failed_attempt_does_not_come_in_under_another_task(self):
        sha = self.worker({"api/x.py": "1"})
        first, a = self.task(commit=sha), self.task(commit=sha)
        sbteam.append(self.tdir, {"type": "attempt", "op": "fail", "task": first, "stage": "build", "gen": 1, "as": "worker", "commit": sha})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], self.on_main("api/x.py")), ([], False))
        self.assertIn(f"same commit as task #{first}", {w["task"]: w["why"] for w in r["waiting"]}[a])

    def test_what_a_change_needs_stays_the_same_after_a_split(self):
        """It reaches further than it announced, which asks for every check. Alone that is no different."""
        a = self.task({"docs/api-fails": "1"}, plan={"paths": ["ui/**"]})
        b = self.task({"docs/b": "1"}, plan={"needs": [a]})
        c = self.task({"docs/c": "1"})
        r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], [x["task"] for x in r["back"]], self.entry(b)["state"]), ([[c]], [a], "queued"), r)

    def test_a_hold_stays_when_a_task_leaves_the_batch(self):
        sha = self.worker({"docs/once": "1"})
        first = self.task(commit=sha)
        a = self.task(commit=self.worker({}, on=sha), plan={"needs": [first]})        # adds nothing
        self.box("land")
        self.cancel(a)
        r = self.box("land")[1]
        self.assertEqual((r["landed"], self.ran("suite")), ([], 2))
        self.assertIn("then passed on these exact files", r["stopped"])

    def test_a_failure_counts_whatever_somebody_changes_afterwards(self):
        """Every check runs because the change reaches further than announced. Then it announces more."""
        a = self.task({"docs/api-fails": "1"}, plan={"paths": ["ui/**"]})
        b = self.task({"docs/b": "1"})
        self.assertIn("limit of test runs", self.box("land", "--budget", 1)[1]["stopped"])
        self.plan(a, paths=["docs/**"])
        r = self.box("land")[1]
        # Alone it is other files, and all they need passes. Both together are the files that failed, also one after the other.
        self.assertEqual(([x["tasks"] for x in r["landed"]], self.entry(b)["state"]), ([[a]], "queued"), r)
        self.assertIn("main itself fails the check api", r["stopped"])

    def test_announcing_more_does_not_make_a_failure_go_away(self):
        a = self.task({"docs/api-fails": "1"}, plan={"paths": ["ui/**"]})
        self.box("land", "--budget", 1)
        self.plan(a, paths=["docs/**"])
        self.publish(a, self.worker({}, on=self.entry(a)["commit"]))        # another commit, the same files
        self.box("submit", a)
        self.assertEqual((self.box("land")[1]["landed"], self.on_main("docs/api-fails")), ([], False))

    def test_a_failure_belongs_to_the_files_and_not_to_the_selection(self):
        a = self.task({"docs/api-fails": "1"}, plan={"paths": ["ui/**"]})
        with mock.patch.object(merge.Work, "to_blame", side_effect=merge.Stop("cut short")):
            self.box("land")
        self.plan(a, paths=["docs/**"])
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [x["task"] for x in r["back"]], self.ran("suite")), ([], [a], 0))

    def test_the_other_half_of_a_batch_was_the_same_files(self):
        sha = self.worker({"docs/api-fails": "1"})
        a = self.task(commit=sha, plan={"paths": ["docs/**"]})
        self.task(commit=self.worker({}, on=sha), plan={"needs": [a], "paths": ["ui/**"]})        # adds nothing, and asks for every check
        r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]], self.on_main("docs/api-fails")), ([], [a], False), r)

    def test_a_result_touches_only_what_it_judged(self):
        a = self.task({"docs/bad": "1"})
        test = self.worker({"docs/test_a": "1"})

        def more_tests():
            self.publish(a, test, "test")
            self.box("submit", a)
        with during(more_tests):
            r = self.box("land", "--budget", 1)[1]
        k = self.state()["tasks"][a]
        self.assertEqual((sbteamattempt.current(k)["state"], self.entry(a)["test"], k["state"]), ("published", test, "claimed"), r)

    def test_new_tests_that_come_while_a_change_is_being_returned(self):
        """Between the queue's "returned" and the end of the attempt: nothing of the new submission is touched."""
        a = self.task({"docs/bad": "1"})
        test, append = self.worker({"docs/test_a": "1"}), sbteam.append

        def in_between(tdir, ev, *args, **kw):
            if ev.get("as") == "lead" and ev["type"] == "attempt" and not self.entry(a)["test"]:
                self.publish(a, test, "test")
                self.box("submit", a)
            return append(tdir, ev, *args, **kw)
        with mock.patch.object(sbteam, "append", in_between), mock.patch.object(merge.Work, "go", lambda w, *_: self.once(w)):
            self.box("land")
        k = self.state()["tasks"][a]
        self.assertEqual((sbteamattempt.current(k)["state"], self.entry(a)["state"], self.entry(a)["test"], k["state"]),
                         ("published", "queued", test, "claimed"))

    def once(self, w):
        w.tip = w.m.fetch("main")
        w.send_back(merge.member(self.entry(1)), "failed", "it fails")

    def test_an_answer_about_something_older_is_refused(self):
        a = self.task({"docs/bad": "1"})
        old = self.entry(a)
        self.publish(a, self.worker({"docs/b": "1"}))
        self.box("submit", a)
        ev = {"type": "merge", "op": "back", "repo": "team:alpha", "target": "main", "run": "d" * 12}
        sbteam.append(self.tdir, {**ev, "op": "claim"})
        with self.assertRaisesRegex(ValueError, "submitted anew"):
            sbteam.append(self.tdir, {**ev, "members": [merge.member(old)]})

    def test_a_prerequisite_finished_without_the_queue(self):
        start = self.main()
        need = self.task({"docs/need": "1"}, submit=False)
        git("update-ref", "refs/heads/main", sbteamattempt.published(self.state()["tasks"][need]), cwd=self.repo)
        sbteam.append(self.tdir, {"type": "done", "task": need, "stage": "build", "gen": 1, "as": "worker", "resolution": "finished", "target": "main"})
        a = self.task({"docs/a": "1"}, on=start, plan={"needs": [need]})
        git("update-ref", "refs/heads/main", start, cwd=self.repo)
        r = self.box("land")[1]
        self.assertEqual(r["landed"], [])
        self.assertIn(f"task #{need}, which it needs, isn't on the target", r["waiting"][0]["why"])
        gone = self.task({"docs/gone": "1"}, submit=False)
        self.cancel(gone)
        self.plan(a, needs=[gone])
        self.assertIn("was cancelled", self.box("land")[1]["waiting"][0]["why"])

    def test_tests_somebody_still_writes(self):
        a = self.task({"api/x.py": "1"})
        sbteam.append(self.tdir, {"type": "attempt", "op": "start", "task": a, "stage": "test", "launch": "t", "base": self.main(), "as": "tester"})
        r = self.box("land")[1]
        self.assertEqual(r["landed"], [])
        self.assertIn("independent tests", r["waiting"][0]["why"])


class Ended(Base):
    def test_nothing_takes_a_landed_task_back(self):
        a = self.task({"docs/a": "1"})
        self.box("land")
        for ev in ({"type": "blocked", "text": "late"}, {"type": "release"}, {"type": "claim", "steal": True}):
            with self.assertRaisesRegex(ValueError, "already done", msg=ev):
                sbteam.append(self.tdir, {**ev, "task": a})
            sbteam.append(self.tdir, {**ev, "task": a}, check=False)
            self.assertEqual(self.state()["tasks"][a]["state"], "done", ev)

    def test_a_queued_task_is_not_finished_any_other_way(self):
        a = self.task({"docs/a": "1"})
        done = {"type": "done", "task": a, "stage": "build", "gen": 1, "as": "worker"}
        for more in ({"resolution": "cancelled", "reason": "No need."}, {"resolution": "finished", "commit": self.entry(a)["commit"], "target": "main",
                                                                         "tip": self.main()}, {}):
            with self.assertRaisesRegex(ValueError, f"merge withdraw {a}|managed work|could not|not on|target", msg=more):
                sbteam.append(self.tdir, {**done, **more})
            sbteam.append(self.tdir, {**done, **more}, check=False)
            self.assertEqual(self.state()["tasks"][a]["state"], "claimed", more)
        self.box("withdraw", a)
        sbteam.append(self.tdir, {**done, "resolution": "cancelled", "reason": "No need."})
        self.assertEqual(self.state()["tasks"][a]["state"], "done")

    def wait(self, i, timeout=0.3):
        return sbteam.wait_for(self.tdir, "carol", "", f"task:{i}", 0, timeout)

    def test_only_what_really_happened_wakes_who_waits(self):
        a = self.task({"docs/a": "1"})
        OnlyANote.forge(self, a, self.entry(a)["commit"])
        self.line(type="done", task=a)
        self.assertEqual(self.wait(a), [])
        self.line(op="free")
        self.box("land")
        self.assertEqual([e["op"] for e in self.wait(a)], ["landed"])

    def test_an_outdated_landing_wakes_nobody(self):
        a = self.task({"docs/a": "1"})
        with at_the_push(lambda: self.verdict(a, "waiting")):
            self.box("land")
        self.assertEqual([e["type"] for e in self.wait(a)], ["blocked"])

    def test_a_repository_that_is_busy_for_a_moment(self):
        a = self.task({"docs/a": "1"})
        self.box("land")
        os.environ["HOME"] = os.path.join(self.tmp, "home-of-bob")
        real, n = merge.confirm, []

        def busy(tdir, events):
            n.append(1)
            if len(n) > 1:
                real(tdir, events)
        with mock.patch.object(merge, "confirm", busy), mock.patch.object(sbteam.Watch, "wait", lambda *_: False):
            self.assertEqual([e["op"] for e in self.wait(a, 5)], ["landed"])

    line = lambda self, **ev: OnlyANote.line(self, **ev)  # noqa: E731


class SameFiles(Base):
    def test_another_account_does_not_get_a_held_candidate_through(self):
        self.task({"docs/once": "1"})
        self.box("land")
        os.environ["HOME"] = home = os.path.join(self.tmp, "home-of-bob")
        os.makedirs(home)
        with open(os.path.join(home, ".gitconfig"), "w") as f:
            f.write("[user]\n\tname = bob\n\temail = bob@example.net\n")
        r = self.box("land")[1]
        self.assertEqual((r["landed"], self.ran("suite")), ([], 2))
        self.assertIn("these exact files", r["stopped"])


class WhoIsToBlame(Base):
    def by_files(self, says):
        """The check's result from the files it sees: says(names) -> outcome."""
        run = checks.run

        def look(name, check, tree, *args, **kw):
            r = run(name, {**check, "run": ["true"]}, tree, *args, **kw)
            said = says(name, {f for _, _, fs in os.walk(tree) for f in fs})
            return {**r, "outcome": said, "why": "" if said == "passed" else said, "code": 0 if said == "passed" else 1}
        return mock.patch.object(checks, "run", look)

    def test_a_target_that_fails_in_its_own_way_excuses_nothing(self):
        """Nothing lands until it is repaired, nobody's change is returned meanwhile, and what failed stays failed."""
        self.advance({"docs/broken": "1"})
        a, b = self.task({"docs/first": "1"}), self.task({"docs/b": "1"})
        with self.by_files(lambda name, files: "failed" if {"first", "broken"} & files else "passed"):
            for _ in range(2):
                r = self.box("land")[1]
                self.assertEqual((r["landed"], r["back"]), ([], []))
                self.assertIn("main itself fails the check suite", r["stopped"])
            for x in merge.queue(self.state())["failed"].values():
                self.assertTrue(all(x.values()))
            self.advance({"docs/broken": None})
            r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], [x["task"] for x in r["back"]]), ([[b]], [a]), r)

    def test_nothing_lands_on_a_target_that_fails_a_check_itself(self):
        """Not even what never needed that check. Only what passes it, and everything again once the target does."""
        self.advance({"docs/broken": "1"})
        a, b = self.task({"api/a": "1"}), self.task({"docs/b": "1"})
        sick = []
        with self.by_files(lambda name, files: "failed" if name == "api" and ("broken" in files or sick) else "passed"):
            self.assertIn("Whoever looks after main has to repair that", self.box("land", a)[1]["stopped"])
            r = self.box("land", b)[1]
            self.assertEqual((r["landed"], r["back"], self.on_main("docs/b")), ([], [], False), r)
            self.assertIn("main itself fails the check api", r["stopped"])
            self.assertEqual([(x["target"], x["check"]) for x in self.box("status")[1]["broken"]], [("main", "api")])
            tip = self.main()
            self.advance({"docs/else": "1"})
            self.assertIn("main itself fails", self.box("land", a)[1]["stopped"])
            git("update-ref", "refs/heads/main", tip, cwd=self.repo)            # and back: that isn't forgotten
            self.advance({}, "the same files")
            self.assertEqual(self.box("land", b)[1]["landed"], [])
            fix = self.task({"docs/broken": None})
            self.assertEqual(self.box("land", fix)[1]["landed"][0]["tasks"], [fix])
            self.assertEqual(sorted(i for x in self.box("land")[1]["landed"] for i in x["tasks"]), [a, b])
            c, d = self.task({"api/c": "1"}), self.task({"docs/d": "1"})
            sick.append(1)                           # trouble of the machine, and it passes
            self.assertIn("main itself fails", self.box("land", c)[1]["stopped"])
            self.assertEqual(self.box("land", d)[1]["landed"], [])
            sick.clear()                             # what failed meanwhile stays failed, like anywhere else
            self.assertEqual([x["task"] for x in self.box("land", d)[1]["back"]], [d])
            e = self.task({"docs/e": "1"})
            self.assertEqual(self.box("land", e)[1]["landed"][0]["tasks"], [e])

    def test_a_change_that_breaks_a_check_while_the_target_fails_it(self):
        """It is seen to fail during the outage, and nothing of that is forgotten afterwards. What was fine then has to show it, too."""
        a = self.task({"api/a": "1"})
        sick = [1]
        with self.by_files(lambda name, files: "failed" if name == "api" and (sick or "breaks" in files) else "passed"):
            self.box("land", a)
            b = self.task({"docs/breaks": "1"})
            self.assertIn("main itself fails", self.box("land", b)[1]["stopped"])
            sick.clear()
            c = self.task({"docs/breaks": "2"})                 # never tried during the outage
            for i in (b, c):
                r = self.box("land", i)[1]
                self.assertEqual((r["landed"], [x["task"] for x in r["back"]]), ([], [i]), r)
        self.assertFalse(self.on_main("docs/breaks"))

    def test_two_checks_the_target_fails(self):
        self.advance({"docs/broken": "1"})
        with self.by_files(lambda name, files: "failed" if name != "suite" and "broken" in files else "passed"):
            for path in ("api/a", "ui/a.js"):
                self.box("land", self.task({path: "1"}))
                self.advance({f"docs/{path[:2]}": "1"})
        r = self.box("status")[1]["broken"]
        self.assertEqual({(x["repo"], x["target"], x["check"]) for x in r}, {("team:alpha", "main", "api"), ("team:alpha", "main", "ui")})

    def test_a_plan_that_changes_right_before_the_answer(self):
        a = self.task({"docs/api-fails": "1"}, plan={"paths": ["docs/**"]})
        real = merge.Work.as_judged

        def then_it_announces_less(w, c, state):
            ok = real(w, c, state)
            self.plan(a, paths=["ui/**"])
            return ok
        with mock.patch.object(merge.Work, "as_judged", then_it_announces_less):
            code, r = self.box("check", a)
        self.assertEqual((code, r["passed"]), (1, []), r)
        self.assertEqual(self.box("check", a)[1]["back"][0]["task"], a)

    def test_a_target_that_moves_away_while_it_is_asked_and_comes_back(self):
        self.advance({"docs/broken": "1"})
        a, b, tip, asked = self.task({"api/a": "1"}), self.task({"docs/b": "1"}), self.main(), []

        def says(name, files):
            if name == "api" and "a" not in files and not asked:
                asked.append(self.advance({"docs/else": "1", "docs/broken": None}))
            return "failed" if name == "api" and "broken" in files else "passed"
        with self.by_files(says):
            self.box("land", a)
            self.assertTrue(asked)
            git("update-ref", "refs/heads/main", tip, cwd=self.repo)
            r = self.box("land", b)[1]
        self.assertEqual(r["landed"], [])
        self.assertIn("main itself fails the check api", r["stopped"])

    def test_files_that_failed_beside_a_broken_target_stay_failed(self):
        a = self.task({"docs/a": "1"})
        broken = [True] * 3                      # twice for the change, once for the target, which passes when it is asked again
        with self.by_files(lambda name, files: "failed" if broken and broken.pop() else "passed"):
            self.assertIn("main itself fails", self.box("land")[1]["stopped"])
            r = self.box("land")[1]
        self.assertEqual((r["landed"], [x["task"] for x in r["back"]]), ([], [a]), r)

    def test_a_target_that_was_repaired_during_the_checks(self):
        a = self.task({"docs/new": "1"})
        with self.by_files(lambda name, files: "failed" if "new" in files and "fitting" not in files else "passed"), \
                during(lambda: self.advance({"docs/fitting": "1"})):
            r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], r["back"]), ([[a]], []), r)

    def test_a_conflict_that_was_settled_meanwhile(self):
        start = self.main()
        a = self.task({"shared.txt": "one\nb\nc\n"})
        self.advance({"shared.txt": "two\nb\nc\n"})
        real, once = merge.Work.candidate, []

        def candidate(w, *args):
            r = real(w, *args)
            if not once:
                once.append(git("update-ref", "refs/heads/main", start, cwd=self.repo))
            return r
        with mock.patch.object(merge.Work, "candidate", candidate):
            r = self.box("land")[1]
        self.assertEqual(([x["tasks"] for x in r["landed"]], r["back"]), ([[a]], []), r)

    def test_a_held_failure_of_a_check_that_is_gone(self):
        less = MAP.replace('[checks.api]\nrun = ["fake-check", "api"]\nrunner = "exit-code"\n', "").replace('"api/**" = ["api"]\n', "")
        for policy in ("hold", "allow"):
            with self.subTest(policy):
                self.advance({checks.FILE: MAP.replace("version = 1", f'version = 1\nflaky = "{policy}"')})
                new = less.replace("version = 1", f'version = 1\nflaky = "{policy}"')
                a = self.task({checks.FILE: new, f"docs/{policy}": "1"})
                fails = [True, False]
                run = checks.run

                def once(name, check, tree, *args, **kw):
                    return run(name, {**check, "run": ["false" if name == "api" and fails and fails.pop(0) else "true"]}, tree, *args, **kw)
                with mock.patch.object(checks, "run", once), mock.patch.object(merge.Work, "push", side_effect=merge.Stop("cut short")):
                    self.box("land")
                self.advance({checks.FILE: new})
                r = self.box("land")[1]
                self.assertEqual((r["landed"], r["back"], self.entry(a)["state"]), ([], [], "queued"), r)
                self.assertIn("isn't in the project's list any more", r["stopped"])
                self.publish(a, self.worker({f"docs/{policy}": "2"}))
                self.box("submit", a)
                self.assertEqual(self.box("land")[0], 0)

    def test_every_task_asked_for_has_to_pass(self):
        need = self.task({"docs/a": "1"})
        a = self.task({"docs/bad": "1"}, plan={"needs": [need]})
        code, r = self.box("check", a)
        self.assertEqual((code, r["ok"], r["passed"][0]["tasks"], r["missing"]), (1, False, [need], [a]))
        self.assertIn("suite", {w["task"]: w["why"] for w in r["waiting"]}[a])
        self.assertEqual(self.box("check", need)[0], 0)
        self.assertEqual(self.box("land", need)[0], 0)
        self.assertEqual(self.box("land", need)[0], 0)               # asked again: it is there

    def test_asked_again_after_the_target_was_set_back(self):
        start = self.main()
        a = self.task({"docs/a": "1"})
        self.box("land", a)
        git("update-ref", "refs/heads/main", start, cwd=self.repo)
        for op in ("land", "check"):
            code, r = self.box(op, a)
            self.assertEqual((code, r["missing"]), (1, [a]))
            self.assertIn("landed once, and main doesn't have it now", " ".join(r["notes"]))
        self.assertIn("landed once", self.box("submit", a)[1]["tasks"][0]["error"])

    def test_a_check_is_only_fine_for_what_is_there_at_its_end(self):
        a = self.task({"docs/a": "1"})
        with during(lambda: self.box("withdraw", a)):
            code, r = self.box("check", a)
        self.assertEqual((code, r["passed"], r["missing"]), (1, [], [a]))
        self.box("submit", a)
        with during(lambda: self.advance({"docs/bad": "1"})):
            code, r = self.box("check", a)
        self.assertEqual((code, r["passed"]), (1, []), r)

    def test_a_target_that_moves_at_the_very_end(self):
        a = self.task({"docs/a": "1"})
        real = merge.Work.as_judged

        def then_it_moves(w, c, state):
            ok = real(w, c, state)
            self.advance({"docs/else": "1"})
            return ok
        for ids in ([], [a]):
            with mock.patch.object(merge.Work, "as_judged", then_it_moves):
                code, r = self.box("check", *ids)
            self.assertEqual((code, r["passed"]), (1, []))
            self.assertIn("changed since", " ".join(r["notes"]))

    def test_submitted_again_with_other_tests_while_the_review_is_open(self):
        a = self.task({"docs/a": "1"}, submit=False)
        self.publish(a, self.worker({"docs/t": "1"}), "test")
        self.box("submit", a)
        old = self.entry(a)["test"]
        self.publish(a, self.worker({"docs/t": "2"}), "test")
        self.verdict(a, "waiting")
        code, r = self.box("submit", a)
        self.assertEqual((code, r["ok"], self.entry(a)["test"]), (1, False, old))
        self.assertIn("review isn't finished", r["tasks"][0]["error"])

    def test_focused_tests_everything_it_was_asked_for(self):
        self.advance({checks.FILE: MAP.replace("version = 1", "version = 1\nbatch = 1")})
        a, b = self.task({"ui/a.js": "1"}), self.task({"api/bad": "1"})
        code, r = self.box("check", a, b, "--focused")
        self.assertEqual((code, r["tasks"], sorted(self.ran())), (1, [a, b], ["api", "ui"]))
        c, d = self.task({"shared.txt": "one\nb\nc\n"}), self.task({"shared.txt": "two\nb\nc\n"})
        code, r = self.box("check", c, d, "--focused")
        self.assertEqual((code, r["tasks"], [x["task"] for x in r["missing"]]), (1, [c], [d]))
        with during(lambda: self.box("withdraw", a)):
            self.assertEqual(self.box("check", a, "--focused")[0], 1)


class OneOrder(Base):
    """The project's first step makes something the suite rests on. Without it the suite passes, and means nothing."""
    conf = MAP.replace("version = 1", 'version = 1\nfirst = ["build"]') + "\n"
    conf = conf.replace("[checks.suite]", '[checks.build]\nrun = ["sh", "-c", "echo build >> $RUNLOG; mkdir -p docs; echo out > .git-out"]\n'
                        'runner = "exit-code"\n[checks.suite]')

    def watch(self, api_fails):
        """The suite fails after the build where docs/release is; the api check fails while the list has something in it."""
        run, built = checks.run, set()

        def look(name, check, tree, *args, **kw):
            r = run(name, check, tree, *args, **kw)
            built.update([tree] if name == "build" else [])
            files = {f for _, _, fs in os.walk(tree) for f in fs}
            bad = name == "api" and api_fails or name == "suite" and "release" in files and tree in built
            self.order.append((os.path.basename(tree), name))
            return {**r, "outcome": "failed" if bad else r["outcome"], "why": "exit code 1" if bad else r["why"]}
        self.order = []
        return mock.patch.object(checks, "run", look)

    def test_what_failed_before_adds_to_what_runs_and_not_to_when(self):
        sick = [1]
        with self.watch(sick):
            self.box("land", self.task({"api/a": "1"}))         # the target fails that check, too
            sick.clear()
            a = self.task({"docs/release": "1"})
            r = self.box("land", a)[1]
        self.assertEqual((r["landed"], [x["task"] for x in r["back"]], self.on_main("docs/release")), ([], [a], False), r)
        first = {}
        for tree, name in self.order:
            first.setdefault(tree, name)
        self.assertEqual(set(first.values()), {"build"}, self.order)      # in every working copy, the target's own too

    def test_a_first_step_that_fails_on_the_target(self):
        a, run = self.task({"api/a": "1"}), checks.run
        with mock.patch.object(checks, "run", lambda name, check, *args, **kw: run(name, {**check, "run": ["false"]}, *args, **kw)):
            r = self.box("land", a)[1]
        self.assertEqual((r["landed"], r["back"]), ([], []))
        self.assertIn("main itself fails the check build", r["stopped"])

    def test_a_focused_check_after_an_outage(self):
        """It asks about this change, not about landing."""
        sick = [1]
        with self.watch(sick):
            self.box("land", self.task({"api/a": "1"}))
            sick.clear()
            code, r = self.box("check", self.task({"ui/a.js": "1"}), "--focused")
        self.assertEqual((code, [x["check"] for x in r["checks"]]), (0, ["build", "ui"]), r)


class ItsOwnRun(Base):
    conf = MAP.replace("version = 1", 'version = 1\nflaky = "allow"')

    def test_another_account_s_pass_is_not_this_one_s(self):
        """The project lets unsteady checks through. Who lands still needs them green in this very run."""
        a = self.task({"docs/a": "1"})
        fails = [True, False, True, True]         # one account sees it fail and pass, the other sees it fail
        run = checks.run

        def by_turns(name, check, tree, *args, **kw):
            check = {**check, "run": ["false"] if fails and fails.pop(0) else ["true"]}
            return run(name, check, tree, *args, **kw)
        with mock.patch.object(checks, "run", by_turns), mock.patch.object(merge.Work, "to_blame", return_value=True):
            self.assertEqual(self.box("check")[1]["passed"][0]["tasks"], [a])
            r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]], self.on_main("docs/a")), ([], [a], False), r)


class TwoTargets(Base):
    conf = MAP.replace('["main"]', '["main", "next"]')

    def test_the_other_target_with_the_same_files_turns_out_broken(self):
        """While one is being checked, another run finds that these very files fail a check by themselves."""
        a, tree = self.task({"docs/a": "1"}), git("rev-parse", "main^{tree}", cwd=self.repo)

        def elsewhere():
            ev = {"type": "merge", "repo": "team:alpha", "target": "next", "run": "e" * 12}
            sbteam.append(self.tdir, {**ev, "op": "claim"})
            sbteam.append(self.tdir, {**ev, "op": "broken", "tree": tree, "commit": self.main(), "check": "api", "why": "exit code 1"})
        with during(elsewhere):
            r = self.box("land")[1]
        self.assertIn("turned out to fail the check api itself", " ".join(r["notes"]))
        self.assertEqual(r["landed"][0]["tasks"], [a])             # started over, with that check as well
        self.assertEqual((self.ran("suite"), self.ran("api")), (2, 2))

    def test_one_commit_twice_to_the_same_target(self):
        """The second time for a task whose work came along with the first. Another account finds out about both."""
        start, sha = self.main(), self.worker({"docs/a": "1"})
        a = self.task(commit=sha)
        self.box("land")
        b = self.task(commit=sha)
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [b])
        git("update-ref", "refs/heads/main", start, cwd=self.repo)          # set back before the other one looks
        os.environ["HOME"] = os.path.join(self.tmp, "home-of-bob")
        self.box("check")
        self.assertEqual((self.entry(a)["state"], self.entry(b)["state"]), ("queued", "queued"))

    def test_the_same_files_fail_for_the_other_target_meanwhile(self):
        a = self.task({"docs/a": "1"})

        def elsewhere():
            ev = {"type": "merge", "repo": "team:alpha", "target": "next", "run": "e" * 12}
            sbteam.append(self.tdir, {**ev, "op": "claim"})
            sbteam.append(self.tdir, {**ev, "op": "tried", "tree": self.tree, "check": "api", "outcome": "failed", "why": "exit code 1"})
        examine = merge.Work.examine

        def look(w, c, *args):
            self.tree = c["tree"]
            return examine(w, c, *args)
        with during(elsewhere), mock.patch.object(merge.Work, "examine", look), mock.patch.object(merge.Work, "to_blame", return_value=True):
            r = self.box("land")[1]
        self.assertEqual((r["landed"], [b["task"] for b in r["back"]], self.on_main("docs/a")), ([], [a], False), r)
        self.assertIn("failed a check somewhere else", " ".join(r["notes"]))

    def test_the_same_commit_on_its_way_to_both(self):
        first = self.worker({"docs/a": "1"})
        a = self.task(commit=self.worker({"docs/b": "1"}, on=first), submit=False)
        b = self.task(commit=first, submit=False)
        self.plan(a, needs=[b])
        top = sbteamattempt.published(self.state()["tasks"][a])
        for t in ("main", "next"):                   # put there by hand: both are at the same commit
            git("update-ref", f"refs/heads/{t}", top, cwd=self.repo)
        self.box("submit", b, "--target", "next")
        c = self.task(commit=self.worker({}, on=top), submit=False)
        git("update-ref", "refs/heads/main", sbteamattempt.published(self.state()["tasks"][c]), cwd=self.repo)
        git("update-ref", "refs/heads/next", sbteamattempt.published(self.state()["tasks"][c]), cwd=self.repo)
        self.box("submit", c, "--target", "main")
        Trouble.die_at(self, "after push", "--target", "main")
        self.assertEqual(self.entry(c)["state"], "pushing")
        self.box("land", "--target", "next")
        self.box("land", "--target", "main")
        self.assertEqual((self.entry(b)["state"], self.entry(c)["state"]), ("landed", "landed"))


class OnlyANote(Base):
    """The board is what teammates say. The remote is what is."""

    def line(self, **ev):
        with open(os.path.join(self.tdir, sbteam.BOARD), "a") as f:
            f.write(json.dumps({"id": sbteam.last_id(self.tdir) + 1, "ts": time.time(), "by": "bob", "type": "merge", "repo": "team:alpha",
                                "target": "main", "run": "a" * 12, **ev}) + "\n")

    def forge(self, a, commit, test=""):
        members = [[a, self.entry(a)["commit"], test, self.entry(a)["seq"]]]
        self.line(op="claim")
        self.line(op="push", commit=commit, base=self.main(), members=members)
        self.line(op="landed", commit=commit, members=members)
        return members

    def test_a_landing_somebody_wrote_by_hand(self):
        a = self.task({"docs/a": "1"})
        self.forge(a, self.entry(a)["commit"])
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        row = self.box("status")[1]["entries"][0]
        self.assertEqual((row["state"], row["unconfirmed"]), ("pushing", self.entry(a)["commit"]))
        self.assertIn("doesn't confirm", row["why"])
        self.assertIn("not confirmed on the remote", sbteam.board_text("alpha", self.tdir))
        self.line(op="free")
        r = self.box("land")[1]
        self.assertEqual((r["landed"][0]["tasks"], self.state()["tasks"][a]["state"]), ([a], "done"))

    def test_a_landing_through_the_command_s_own_door(self):
        a = self.task({"docs/a": "1"})
        sha, run = self.entry(a)["commit"], {"type": "merge", "repo": "team:alpha", "target": "main", "run": "a" * 12}
        sbteam.append(self.tdir, {**run, "op": "claim"})
        with self.assertRaisesRegex(ValueError, "only the run that built"):
            sbteam.append(self.tdir, {**run, "op": "push", "commit": sha, "base": self.main(), "members": [[a, sha, "", self.entry(a)["seq"]]]})
        with self.assertRaisesRegex(ValueError, "nothing like this"):
            sbteam.append(self.tdir, {**run, "op": "landed", "commit": sha, "members": [[a, sha, "", self.entry(a)["seq"]]]})
        sbteam.append(self.tdir, {**run, "op": "push", "commit": sha, "base": self.main(), "members": [[a, sha, "", self.entry(a)["seq"]]]}, check=False)
        with self.assertRaisesRegex(ValueError, "real remote"):
            sbteam.append(self.tdir, {**run, "op": "landed", "commit": sha, "members": [[a, sha, "", self.entry(a)["seq"]]]})
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")

    def test_a_landing_without_its_tests(self):
        a = self.task({"api/x.py": "1"}, submit=False)
        test = self.worker({"api/test_x.py": "1"})
        self.publish(a, test, "test")
        self.box("submit", a)
        build = self.entry(a)["commit"]
        git("update-ref", "refs/heads/main", build, cwd=self.repo)
        self.forge(a, build, test)
        self.line(op="free")
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        r = self.box("land")[1]
        self.assertTrue(self.on_main("api/test_x.py"), r)
        self.assertEqual(self.state()["tasks"][a]["state"], "done")

    def test_each_account_looks_for_itself(self):
        a = self.task({"docs/a": "1"})
        self.box("land")
        os.environ["HOME"] = os.path.join(self.tmp, "home-of-bob")
        events = [json.loads(ln) for ln in open(os.path.join(self.tdir, sbteam.BOARD))]
        self.assertNotEqual(sbteam.fold(events)["tasks"][a]["state"], "done")
        sbteam.read_events(self.tdir)        # looks into the team's repository
        self.assertEqual(sbteam.fold(events)["tasks"][a]["state"], "done")

    def test_another_account_and_another_repository(self):
        other = os.path.join(self.tmp, "other.git")
        git("clone", "-q", "--bare", self.repo, other)
        a = self.task({"docs/a": "1"}, submit=False)
        for op in ("submit", "land"):
            self.assertEqual(self.box(op, a, "--repo", other)[0], 0)
        self.assertFalse(self.on_main("docs/a"))
        os.environ["HOME"] = os.path.join(self.tmp, "home-of-bob")
        self.assertIn("doesn't confirm", self.box("status")[1]["entries"][0]["why"])
        self.assertEqual(self.box("status", "--repo", other)[1]["entries"][0]["state"], "landed")
        self.assertEqual(self.state()["tasks"][a]["state"], "done")

    def test_done_by_hand_does_not_finish_a_queued_task(self):
        a = self.task({"docs/a": "1"})
        self.line(type="done", task=a)
        self.assertEqual(self.state()["tasks"][a]["state"], "claimed")

    def test_impossible_times(self):
        for ts in (float("inf"), float("nan"), 1e308, 10 ** 400, -1, True, "x", None):
            state = {"tasks": {}, "locks": {}}
            for op in ("claim", "renew", "free"):
                merge.fold(state, {"id": 1, "type": "merge", "op": op, "repo": "team:alpha", "target": "main", "run": "a" * 12, "ts": ts})
            self.assertEqual(merge.queue(state)["claims"], {}, ts)


class OneAddress(Base):
    def test_git_settings_do_not_send_the_push_elsewhere(self):
        other = os.path.join(self.tmp, "other.git")
        git("clone", "-q", "--bare", self.repo, other)
        start = git("rev-parse", "main", cwd=other)
        with open(os.path.join(self.tmp, "home", ".gitconfig"), "a") as f:
            f.write(f'[url "{other}"]\n\tpushInsteadOf = {self.repo}\n\tinsteadOf = {self.repo}/\n')
        who = {f"GIT_{r}_{f}": "bob" for r in ("AUTHOR", "COMMITTER") for f in ("NAME", "EMAIL")}
        with mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, **who):
            a = self.task({"docs/a": "1"})
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [a])
        self.assertEqual((git("rev-parse", "main", cwd=other), self.on_main("docs/a")), (start, True))

    def test_how_to_sign_in_is_taken_over_and_nothing_else(self):
        with open(os.path.join(self.tmp, "home", ".gitconfig"), "a") as f:
            f.write('[credential "https://example.net"]\n\thelper = "!f() { echo \\"x\\"; }; f"\n[http]\n\textraHeader = "Authorization: x"\n'
                    '\tproxy = http://100.64.0.9:1\n[core]\n\thooksPath = /x\n')
        ctx = sbteam.Context("alpha", self.tdir, "ada", "", {}, None)
        m = merge.Mirror(ctx, self.repo, "team:alpha")
        got = git("config", "--file", m.global_conf, "--list").splitlines()
        self.assertEqual(sorted(got), ['credential.https://example.net.helper=!f() { echo "x"; }; f', "http.proxy=http://100.64.0.9:1"])

    def test_never_into_a_repository_somebody_works_in(self):
        ctx = sbteam.Context("alpha", self.tdir, "ada", "", {}, None)
        work = os.path.join(self.tmp, "work")
        git("clone", "-q", self.repo, work)
        git("config", "receive.denyCurrentBranch", "updateInstead", cwd=work)
        self.assertEqual(merge.where_is(f"file://{work}", ctx), (self.repo, "team:alpha"))     # stands for where it is pushed to
        second = os.path.join(self.tmp, "second")
        git("clone", "-q", work, second)
        alone = os.path.join(self.tmp, "alone")
        git("init", "-q", alone)
        bare = os.path.join(self.tmp, "with tree.git")
        git("clone", "-q", "--bare", self.repo, bare)
        self.assertEqual(merge.where_is("file://" + bare.replace(" ", "%20"), ctx)[0], bare)
        git("worktree", "add", "-q", os.path.join(self.tmp, "tree"), "main", cwd=bare)
        for x in (second, f"file://{second}", alone, f"file://{alone}", os.path.join(alone, ".git"), bare, f"file://{bare}",
                  os.path.join(self.repo, "objects"), "file://elsewhere/x"):
            with self.assertRaises(merge.Stop, msg=x):
                merge.where_is(x, ctx)

    def test_a_checkout_that_pushes_somewhere_else(self):
        ctx = sbteam.Context("alpha", self.tdir, "ada", "", {}, None)
        for n, args in enumerate((("remote.origin.pushurl", "/elsewhere"), ("remote.pushDefault", "fork"), ("branch.main.pushRemote", "fork"),
                                  ("url./elsewhere.pushInsteadOf", self.repo), ("url./elsewhere.insteadOf", self.repo), ("--add", "remote.origin.url", "/two"))):
            work = os.path.join(self.tmp, f"work{n}")
            git("clone", "-q", self.repo, work)
            self.assertEqual(merge.where_is(work, ctx)[1], "team:alpha")
            git("config", *args, cwd=work)
            with self.assertRaisesRegex(merge.Stop, "--repo", msg=args):
                merge.where_is(work, ctx)


class AsStored(Base):
    def test_settings_and_attributes_change_nothing_a_check_sees(self):
        home = os.path.join(self.tmp, "home")
        with open(os.path.join(home, ".gitconfig"), "a") as f:
            f.write('[filter "x"]\n\tsmudge = sed s/ABC/WRONG/\n\tclean = cat\n[core]\n\tautocrlf = true\n')
        os.makedirs(os.path.join(home, ".config", "git"))
        with open(os.path.join(home, ".config", "git", "attributes"), "w") as f:
            f.write("* filter=x\n")
        with mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, XDG_CONFIG_HOME="/nowhere", GIT_AUTHOR_NAME="bob", GIT_AUTHOR_EMAIL="b@example.net",
                             GIT_COMMITTER_NAME="bob", GIT_COMMITTER_EMAIL="b@example.net"):
            self.task({"docs/a": "ABC $Id$\n", "docs/.gitattributes": "* ident eol=crlf\n"})
        seen = []
        run = checks.run

        def look(name, check, tree, *args, **kw):
            with open(os.path.join(tree, "docs/a"), "rb") as f:
                seen.append(f.read())
            return run(name, check, tree, *args, **kw)
        with mock.patch.object(checks, "run", look):
            self.assertEqual(self.box("land")[0], 0)
        stored = subprocess.run(["git", "cat-file", "blob", "main:docs/a"], cwd=self.repo, capture_output=True).stdout
        self.assertEqual(set(seen), {stored})
        self.assertIn(b"ABC $Id$", stored)

    def test_a_project_with_filters_is_refused(self):
        lfs = "[attr]big filter=lfs\n*.bin big\n"
        a = self.task({".gitattributes": lfs, "docs/x.bin": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["back"][0]["task"]), ([], a))
        self.assertIn("Git LFS", r["back"][0]["why"])
        self.advance({".gitattributes": lfs, "docs/x.bin": "1"})
        self.assertIn("exactly as they are stored", self.box("check")[1]["error"])


class NothingRan(Base):
    conf = MAP.replace('run = ["fake-check", "suite"]\nrunner = "exit-code"',
                       f'run = [{json.dumps(sys.executable)}, "-m", "unittest", "discover", "-s", "tests"]\nrunner = "unittest"')

    def test_a_suite_that_only_skips(self):
        text = "import unittest\n\n\nclass T(unittest.TestCase):\n    {}def test(self):\n        pass\n"
        a = self.task({"tests/test_a.py": text.format("@unittest.skip('later')\n    ")})
        r = self.box("land")[1]
        self.assertEqual(r["landed"], [])
        self.assertNotEqual(self.state()["tasks"][a]["state"], "done")
        self.publish(a, self.worker({"tests/test_a.py": text.format("")}))
        self.box("submit", a)
        self.assertEqual(self.box("land")[0], 0)


class TimeLimit(Base):
    conf = MAP.replace('[checks.suite]\n', '[checks.suite]\ntimeout = 1\n')

    def test_it_starts_with_the_check_and_not_in_the_queue(self):
        with open(os.path.join(self.tmp, "bin", "heavy"), "w") as f:
            f.write('#!/bin/sh\nsleep 1.2\nshift\nexec "$@"\n')
        a = self.task({"docs/a": "1"})
        self.assertEqual(self.box("land")[1]["landed"][0]["tasks"], [a])
        b = self.task({"docs/slow": "1"})
        r = self.box("land")[1]
        self.assertEqual((r["landed"], r["back"][0]["task"]), ([], b))
        self.assertIn("time limit", r["back"][0]["why"])


class GettingOut(Base):
    def test_a_push_that_took_the_list_of_checks_away(self):
        a = self.task({checks.FILE: None})
        Trouble.die_at(self, "after the push")
        self.assertEqual((self.entry(a)["state"], self.box("withdraw", a)[0]), ("pushing", 1))
        self.box("check")
        self.assertEqual(self.state()["tasks"][a]["state"], "done")

    def test_a_target_that_is_gone(self):
        a = self.task({"docs/a": "1"})
        Trouble.die_at(self, "after push")
        git("update-ref", "-d", "refs/heads/main", cwd=self.repo)
        self.assertIn("no branch main", self.box("check", "--target", "main")[1]["stopped"])
        self.assertEqual((self.entry(a)["state"], self.box("withdraw", a)[0]), ("queued", 0))

    def test_hosted_merging_is_said_to_be_missing(self):
        with self.assertRaisesRegex(checks.BadMap, "land"):
            checks.parse(MAP.replace('"push"', '"hosted"').encode())


class RealParts(Base):
    """Every part as it is, through the commands an agent types."""

    def judge(self):
        pass

    def cli(self, who, *args, ok=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sbteam.main(["--team", "alpha", "--as", who, "--json", *map(str, args)], {})
        self.assertEqual(code, 0 if ok else 1, out.getvalue())
        return json.loads(out.getvalue())

    def test_from_task_to_target(self):
        base = self.main()
        self.cli("lead", "task", "Greet people", "--accept", "The page says hello.", "--paths", "api/**")
        self.cli("lead", "review", "want", 1)
        self.cli("lead", "review", "spec", 1, "--base", base)
        for who, stage, files in (("worker", "build", {"api/hello.py": "print('hello')\n"}), ("tester", "test", {"api/test_hello.py": "pass\n"})):
            out = self.cli(who, "attempt", "start", 1, "--stage", stage, "--launch", f"l-{stage}", "--base", base, "--out", f"o-{stage}")
            self.assertTrue(out)
            sha = self.worker(files, branch=f"o-{stage}")
            self.cli(who, "attempt", "publish", 1, "--stage", stage, "--gen", 1, "--commit", sha)
        self.assertIn("review isn't finished", self.box("submit", 1)[1]["tasks"][0]["error"])
        revision = self.cli("lead", "review", "status", 1)["revision"]
        self.cli("reviewer", "review", "observe", 1, "--revision", revision, "It prints hello.")
        self.cli("reviewer", "review", "compare", 1, "--revision", revision, "passed", "Hello is there.")
        self.cli("reviewer", "review", "verdict", 1, "--revision", revision, "passed", "It does what was asked.")
        self.cli("lead", "merge", "submit", 1)
        self.assertEqual(self.cli("lead", "merge", "check")["passed"][0]["tasks"], [1])
        self.assertEqual((self.main(), self.state()["tasks"][1]["state"]), (base, "claimed"))
        landed = self.cli("lead", "merge", "land")["landed"][0]
        self.assertEqual((landed["tasks"], landed["commit"], self.ran("suite")), ([1], self.main(), 2))
        self.assertTrue(self.on_main("api/hello.py") and self.on_main("api/test_hello.py"))
        k = self.state()["tasks"][1]
        self.assertEqual((k["state"], k["accepted"]), ("done", self.main()))
        self.assertEqual(self.cli("bob", "wait", "--task", 1, "--timeout", 1)["events"][0]["op"], "landed")
        self.assertEqual([r["state"] for r in self.cli("bob", "plan")["rows"]], ["done"])


class AnyOrder(Base):
    """Random sequences of what people and agents do, also in the middle of a run: two targets, two accounts, answers that get lost.
    It keeps its own notes of every check that ran, and judges by those and the board, never by what the queue thinks.
    MERGE_SEEDS=0-99 tries more sequences."""

    conf = MAP.replace('["main"]', '["main", "next"]').replace("version = 1", 'version = 1\nfirst = ["build"]').replace(
        "[checks.suite]", '[checks.build]\nrun = ["fake-check", "build"]\nrunner = "exit-code"\n[checks.suite]')
    KINDS = ["docs/f", "docs/f", "docs/f", "api/f", "ui/f.js", "docs/bad", "docs/once", "docs/once", "docs/api-fails", "docs/api-fails", "docs/api-first",
             "docs/quiet", "shared.txt"]
    ACTS = ["new"] * 6 + ["stack"] * 3 + ["submit"] * 4 + ["paths"] * 4 + ["empty"] * 2 + ["same", "replace", "withdraw", "tests", "publish tests",
                                                                                           "publish tests", "judge", "need", "cancel"]

    API = '[checks.api]\nrun = ["fake-check", "api"]\nrunner = "exit-code"\n'

    def without_api(self, text):
        return text.strip().replace(self.API, "").replace('"api/**" = ["api"]\n', "") + "\n"

    # -- what somebody does --

    def tip(self, target="main"):
        return git("rev-parse", target, cwd=self.repo)

    def change(self, on="origin/main", empty=False):
        self.n += 1
        kind = self.rnd.choice(self.KINDS)
        path = kind if kind in ("shared.txt", "docs/api-fails", "docs/api-first") else f"{kind}{self.n}"
        git("fetch", "-q", cwd=self.work)
        git("checkout", "-q", "--force", "--detach", on, cwd=self.work)
        self.write(self.work, {} if empty else {path: f"{self.n}\n"})
        sha = self.commit(self.work, "work")
        git("push", "-q", "origin", f"HEAD:refs/heads/w-{sha[:10]}", cwd=self.work)
        return sha, path

    def move(self, target=None, how=None):
        """People move the targets: they push something, set one back, put a task's commit there by hand, or make both the same."""
        rnd, builds = self.rnd, [c for k in self.state()["tasks"].values() if (c := sbteamattempt.published(k))]
        how, target = how or rnd.choice(["push", "push", "better", "list", "no tests", "back", "back", "by hand", "by hand", "same"]), target or rnd.choice(["main", "main", "next"])
        if how == "push":
            self.tips.append(self.advance({f"docs/else{self.n}": f"{self.n}\n"}))
        elif how in ("better", "no tests"):        # what failed fits now; or the check finds no tests there
            self.advance({"docs/api-fixed" if how == "better" else "docs/api-none": "1\n"})
        elif how == "list":
            text = git("show", f"main:{checks.FILE}", cwd=self.repo) + "\n"
            self.advance({checks.FILE: self.without_api(text) if self.API in text else
                          text.replace("[checks.ui]", self.API + "[checks.ui]") + '"api/**" = ["api"]\n'})
        elif how == "back":
            git("update-ref", f"refs/heads/{target}", self.tips[0] if rnd.random() < 0.6 else rnd.choice(self.tips), cwd=self.repo)
        elif how == "by hand" and builds:
            sha = rnd.choice(builds)
            for t in ("main", "next") if rnd.random() < 0.6 else (target,):
                git("update-ref", f"refs/heads/{t}", sha, cwd=self.repo)
        else:
            git("update-ref", "refs/heads/next", self.tip(), cwd=self.repo)

    def act(self, what=None, i=None, target=None):
        """What the board refuses is fine: then it doesn't happen."""
        rnd, state = self.rnd, self.state()
        ids = [j for j, k in state["tasks"].items() if k["state"] != "done"]
        i = i or (rnd.choice(ids) if ids else None)
        builds = [c for k in state["tasks"].values() if (c := sbteamattempt.published(k))]
        what = what or rnd.choice(self.ACTS)
        if not i:
            what = "new"
        with contextlib.suppress(ValueError, AssertionError):
            if what in ("new", "same", "stack", "empty"):
                stand = rnd.choice(builds) if what != "new" and builds else "origin/main"
                sha, path = (stand, "docs/x") if what == "same" and builds else self.change(stand, what == "empty")
                done, plan = [j for j, k in state["tasks"].items() if k["state"] == "done"], {}
                if stand in builds and rnd.random() < 0.7:
                    plan["needs"] = [next(j for j, k in state["tasks"].items() if sbteamattempt.published(k) == stand)]
                elif state["tasks"] and rnd.random() < 0.3:
                    plan["needs"] = [rnd.choice(done if done and rnd.random() < 0.7 else sorted(state["tasks"]))]
                if rnd.random() < 0.5:
                    plan["paths"] = rnd.choice([["ui/**"], [path], [path]])
                self.act("submit", self.task(commit=sha, submit=False, plan=plan))
            elif what == "replace":
                self.publish(i, self.change()[0])
            elif what == "submit":
                self.box("submit", i, "--target", target or rnd.choice(["main", "main", "next"]))
            elif what == "withdraw":
                self.box("withdraw", i)
            elif what == "tests":
                sbteam.append(self.tdir, {"type": "attempt", "op": "start", "task": i, "stage": "test", "launch": f"t{self.n}-{i}", "base": self.tip(),
                                          "as": "tester"})
            elif what == "publish tests":
                self.publish(i, self.change()[0], "test")
            elif what == "judge":
                self.verdict(i, rnd.choice(["failed", "passed", "passed", "passed"]))
            elif what == "need":
                sbteam.append(self.tdir, {"type": "update", "task": i, "set": {"needs": [rnd.choice(sorted(state["tasks"]))]}})
            elif what == "paths":
                sbteam.append(self.tdir, {"type": "update", "task": i, "set": {"paths": rnd.choice([["ui/**"], ["docs/**", "api/**"], None])}})
            elif what == "cancel":
                sbteam.append(self.tdir, {"type": "done", "task": i, "stage": "build", "gen": 1, "as": "worker", "resolution": "cancelled",
                                          "reason": "No need."})

    def habit(self):
        """What people do in one go, in between everything else."""
        rnd = self.rnd
        how = rnd.random()
        if how < 0.25:                   # a change takes a check off the list that was unsteady, and somebody else does the same
            text = git("show", f"main:{checks.FILE}", cwd=self.repo)
            if self.API not in text:
                return
            self.n += 1
            git("fetch", "-q", cwd=self.work)
            git("checkout", "-q", "--force", "--detach", "origin/main", cwd=self.work)
            self.write(self.work, {checks.FILE: self.without_api(text), f"docs/once-api{self.n}": "1\n"})
            sha = self.commit(self.work, "work")
            git("push", "-q", "origin", f"HEAD:refs/heads/w-{sha[:10]}", cwd=self.work)
            self.act("submit", self.task(commit=sha, submit=False), "main")
            self.command("check", "main", 12)
            self.move("main", "list")
            self.command("land", "main", 12)
        elif how < 0.4:                  # the target fails a check itself, and work that never needed it comes next
            self.move("main", "no tests")
            for path in (f"api/n{self.n}", f"docs/n{self.n}"):
                git("fetch", "-q", cwd=self.work)
                git("checkout", "-q", "--force", "--detach", "origin/main", cwd=self.work)
                self.write(self.work, {path: "1\n"})
                sha = self.commit(self.work, "work")
                git("push", "-q", "origin", f"HEAD:refs/heads/w-{sha[:10]}", cwd=self.work)
                i = self.task(commit=sha, submit=False)
                self.act("submit", i, "main")
                self.command("land", "main", 12, [i])
        elif how < 0.7:                  # work on top of somebody's push, which is taken back while it is checked
            self.move("main", "push")
            sha, path = self.change()
            self.act("submit", self.task(commit=sha, submit=False, plan={"paths": [path]}), "main")
            self.take_back = True
            self.command("land", "main", 12)
        else:                            # one commit on its way to both targets, and an answer that gets lost
            first = self.change()[0]
            sha = self.change(first)[0]
            a = self.task(commit=first, submit=False)
            self.task(commit=sha, submit=False, plan={"needs": [a]})
            c = self.task(commit=self.change(sha, True)[0], submit=False)
            for t in ("main", "next"):
                git("update-ref", f"refs/heads/{t}", sbteamattempt.published(self.state()["tasks"][c]), cwd=self.repo)
            for i, t in ((a, "next"), (c, "main")):
                self.act("submit", i, t)
            self.lose = True
            for t in ("main", "next", "main"):
                self.command("land", t, 12)

    def command(self, op, target, budget, ids=()):
        home = os.environ["HOME"]
        os.environ["HOME"], self.lost, self.target = self.rnd.choice(self.homes), False, target
        mine = [i for i, e in merge.queue(self.state())["entries"].items() if e["target"] == target]
        ids = [i for i in ids if i in mine] or ([self.rnd.choice(mine)] if mine and self.rnd.random() < 0.3 else [])
        code, r = self.box(op, *ids, "--target", target, "--budget", budget)
        if not code:
            self.assertTrue(all(x["base"] == self.tip(target) for x in r["passed"]), "OLD: fine for an older target")
        if ids and not code:
            e, k = merge.queue(self.state())["entries"].get(ids[0], {}), self.state()["tasks"][ids[0]]
            there = [self.is_in(c, target, self.repo) for c in (e.get("commit"), e.get("test")) if c]
            self.assertTrue(there, "NOT ASKED: said fine without it")
            if e["state"] == "landed":
                self.assertTrue(all(there), "GONE: said it landed, and the target doesn't have it")
            else:
                self.assertTrue(any(ids[0] in x["tasks"] and x["base"] == self.tip(target) for x in r["passed"]), "OLD: fine for an older target")
                self.assertEqual((sbteamattempt.published(k), sbteamattempt.published(k, "test")), (e["commit"], e["test"]), "OLD: fine for an older one")
        if self.rnd.random() < 0.1 and mine:
            ids, self.whose = self.rnd.sample(mine, min(2, len(mine))), "worker"
            code, r = self.box("check", *ids, "--focused", "--target", target)
            self.assertTrue(code or set(ids) <= set(r["tasks"]), "FOCUSED: said fine without testing all")
        self.tidy(target)
        os.environ["HOME"] = home

    # -- what has to hold --

    def is_in(self, sha, tip, where):
        return subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip], cwd=where, capture_output=True).returncode == 0

    def allowed(self, m, commit, target):
        """At the moment the board says yes. What comes later doesn't count."""
        where, state, base = m.git_dir, self.state(), self.tip(target)
        brings = set(git("rev-list", commit, "--not", base, cwd=where).split())
        members = [p for p in merge.queue(state)["pushes"].values() if (p["commit"], p["target"]) == (commit, target)][-1]["members"]
        changed, wide = set(git("diff", "--name-only", "--no-renames", base, commit, cwd=where).split()), False
        for i, build, test, _ in members:
            k = state["tasks"][i]
            self.assertEqual((sbteamattempt.published(k), sbteamattempt.published(k, "test")), (build, test), "APPROVED: not its current commits")
            self.assertIn(k.get("said", "not-needed"), ("passed", "not-needed"), "APPROVED: not reviewed")
            tests = sbteamattempt.current(k, "test")
            self.assertTrue(not tests or tests["state"] in ("published", "accepted"), "APPROVED: tests are still being written")
            for n in k["plan"].get("needs", ()):
                for c in (sbteamattempt.published(state["tasks"][n]), sbteamattempt.published(state["tasks"][n], "test")):
                    self.assertTrue(not c or self.is_in(c, commit, where), "NEEDS: a need isn't there")
            for c in filter(None, (build, test)):
                own = git("diff", "--name-only", "--no-renames", git("merge-base", base, c, cwd=where), c, cwd=where).split()
                changed |= set(own)
                said = k["plan"].get("paths")
                wide |= bool(said) and any(not any(checks.matches(g, p) for g in said) for p in own)
        for i, k in state["tasks"].items():
            theirs = {a["commit"] for a in k.get("attempts", ())} & brings
            self.assertTrue(i in [m[0] for m in members] or not theirs or k.get("resolution"), "STRANGER: work of another task")
        need = {"build", "suite"} | {"api" for p in changed if p.startswith("api/")} | {"ui" for p in changed if p.startswith("ui/")}
        there = set(checks.parse(git("show", f"{base}:{checks.FILE}", cwd=where).encode())["checks"])
        if wide or any(not p.startswith(("api/", "ui/", "docs/")) for p in changed):
            need = {"build", "suite", "api", "ui"}
        need &= there
        tree, me = git("rev-parse", commit + "^{tree}", cwd=where), os.environ["HOME"]
        there_now, last = git("rev-parse", base + "^{tree}", cwd=where), {}
        for n in self.notes:
            if n["tree"] == there_now and n["why"] == "target":
                last[n["name"]] = n["ok"]
        for name in [n for n, ok in last.items() if not ok and n in there]:
            self.assertTrue(any(n["ok"] for n in self.notes if (n["name"], n["commit"]) == (name, commit)), "BROKEN: landed on a target that fails a check")
        bad = {r["name"] for r in self.notes if r["tree"] == tree and r["why"] == "candidate" and not r["ok"]}
        self.assertEqual(bad - there, set(), "HOLD: failed a check that is gone")
        if not self.allow:
            self.assertEqual(bad, set(), "HOLD: these files failed before")
        for name in need | (bad & there):
            mine = [r["ok"] for r in self.notes if (r["name"], r["commit"], r["who"]) == (name, commit, me)]
            self.assertTrue(mine, f"UNCHECKED: {name} never ran for who lands this")
            self.assertTrue(mine[-1], f"NOT GREEN: {name} failed for who lands this")

    def tidy(self, target):
        """After a command that wasn't cut short."""
        for i, e in merge.queue(self.state())["entries"].items():
            self.assertFalse(e["state"] == "pushing" and e["target"] == target and not self.lost, f"STUCK: #{i} is being pushed for good")
        events = sbteam.read_events(self.tdir)[0]
        for n, ev in enumerate(events[self.read:], self.read):
            if ev.get("as") == "lead" and (ev["type"] == "blocked" or ev["type"] == "attempt" and ev["op"] == "fail"):
                state = sbteam.fold(events[:n])
                e, k = merge.queue(state)["entries"].get(ev["task"]), state["tasks"][ev["task"]]
                self.assertTrue(e and e["state"] == "back" and (ev["type"] != "attempt" or e["test"] == sbteamattempt.published(k, "test")),
                                f"WRONG ONE: #{ev['task']} was returned for something else than what is queued now")
        self.read = len(events)

    def one(self, seed):
        import random
        self.rnd, self.n, self.work, self.notes = random.Random(seed), 0, tempfile.mkdtemp(dir=self.tmp), []
        self.allow, self.read, self.lost, self.tips, self.now = self.rnd.random() < 0.4, 0, False, [], ""
        if self.allow:
            self.advance({checks.FILE: self.conf.replace("version = 1", 'version = 1\nflaky = "allow"\nbatch = 1' if self.rnd.random() < 0.3 else
                                                         'version = 1\nflaky = "allow"')})
        self.tips.append(self.tip())
        git("branch", "next", "main", cwd=self.repo)
        git("clone", "-q", self.repo, self.work)
        self.lose, self.take_back, self.target, self.whose = False, False, "main", "worker"
        homes = self.homes = [os.environ["HOME"], os.path.join(self.tmp, "home-of-bob")]
        os.makedirs(homes[1])
        shutil.copy(os.path.join(homes[0], ".gitconfig"), homes[1])
        real, once, examine, append, init = merge.Mirror.git, set(), merge.Work.examine, sbteam.append, merge.Mirror.__init__
        pushes, busy, done, built = [], [], set(), set()

        def git_(m, *args, **kw):
            if args[0] == "fetch" and self.lost == "soon":
                self.lost = True
                raise merge.GitError("no network")
            return real(m, *args, **kw)

        def init_(m, *args):
            init(m, *args)
            self.mirror = m

        def examine_(w, c, *args):
            self.now, self.base = git("rev-parse", c["base"] + "^{tree}", cwd=w.m.git_dir), c["base"]
            self.whose = "candidate"
            try:
                return examine(w, c, *args)
            finally:
                self.whose = "target"

        def run_(name, check, tree, *args, **kw):
            """The made-up check, without a program: thousands of these run."""
            sha, files = git("rev-parse", "HEAD", "HEAD^{tree}", cwd=tree).split()
            here = [os.path.basename(f) for f in git("ls-files", cwd=tree).splitlines()]
            built.update([tree] if name == "build" else [])
            self.assertIn(tree, built, f"ORDER: {name} ran before the step it rests on")
            first = [(f, os.environ["HOME"]) for f in here if f.startswith("once-api" if name == "api" else "once")
                     and (name == "api" or not f.startswith("once-api")) and (f, os.environ["HOME"]) not in once]
            fails = f"{name}-fails" in here and f"{name}-fixed" not in here or f"{name}-first" in here
            why = "exit code 1" if first or fails or any(f.startswith("bad") for f in here) else \
                "no test in it passed" if f"{name}-none" in here or any(f.startswith("quiet") for f in here) else ""
            ok, outcome = not why, "failed" if why else "passed"
            once.update(first[:1])                  # fails the first time, for each account
            self.notes.append({"name": name, "commit": sha, "tree": files, "why": self.whose, "who": os.environ["HOME"],
                               "ok": ok, "said": outcome})
            if self.rnd.random() < 0.25:
                self.rnd.choice([self.act, self.act, self.move, lambda: self.move(self.target, "back"), lambda: self.move(self.target, "back")])()
            if self.take_back:
                self.take_back = False
                git("update-ref", "refs/heads/main", self.tips[-2], cwd=self.repo)
            open(kw.get("log") or args[0], "w").close()
            return {"check": name, "outcome": outcome, "why": why, "code": int(not ok), "secs": 0.1}

        def append_(tdir, ev, *args, **kw):
            if ev.get("as") == "lead" and ev["type"] in ("attempt", "blocked") and ev.get("op") != "accept" and not busy and self.rnd.random() < 0.5:
                busy.append(1)
                for what in ("tests", "publish tests", "submit"):
                    self.act(what, ev["task"])
                busy.clear()
            if ev.get("op") == "back" and ev.get("kind") == "failed":
                self.assertEqual(self.base, self.tip(ev["target"]), "OLD TARGET: returned for what it did to a target that has moved since")
                last = [n["ok"] for n in self.notes if (n["name"], n["tree"], n["why"]) == (ev["check"], self.now, "target")]
                self.assertNotEqual(last[-1:], [False], "BLAMED: returned though the target fails it too")
            stored = append(tdir, ev, *args, **kw)
            if ev.get("as") == "lead" and ev["type"] == "merge" and not busy:
                busy.append(1)
                if ev["op"] == "push":
                    pushes.append(ev["commit"])
                    self.allowed(self.mirror, ev["commit"], ev["target"])
                    if self.lose or self.rnd.random() < 0.35:
                        self.lost, self.lose = "soon", False
                elif ev["op"] != "free" and self.rnd.random() < 0.1:       # after that there is nothing left to look at again
                    self.rnd.choice([self.act, self.move])()
                busy.clear()
            return stored
        with mock.patch.object(merge.Mirror, "git", git_), mock.patch.object(checks, "run", run_), mock.patch.object(merge.Work, "examine", examine_), \
                mock.patch.object(sbteam, "append", append_), mock.patch.object(merge.Mirror, "__init__", init_):
            target = "main"
            for _ in range(16):
                step = self.rnd.random()
                if step < 0.08:
                    self.habit()
                elif step < 0.4:
                    self.act()
                elif step < 0.9:
                    if step > 0.65:             # the same once more, after something small
                        self.rnd.choice([lambda: self.act("paths"), lambda: self.act("paths"), lambda: self.act("withdraw"), lambda: None])()
                    else:
                        target = self.rnd.choice(["main", "main", "next"])
                    self.command(self.rnd.choice(["land", "land", "check"]), target, self.rnd.choice([1, 1, 2, 12]))
                else:
                    self.move()
                state = self.state()
                now = {i for i, k in state["tasks"].items() if k["state"] == "done" and not k.get("resolution")}
                for e in [merge.queue(state)["entries"][i] for i in now - done]:
                    for c in filter(None, (e["commit"], e["test"])):
                        self.assertTrue(any(self.is_in(c, t, self.repo) for t in (e["landed"], "main", "next")), "DONE: but not on the target")
                done |= now
        if os.environ.get("MERGE_SEEDS"):
            print("seed", seed, "pushes", len(pushes), "done", len(done), file=sys.stderr)


def _seeds():
    for part in os.environ.get("MERGE_SEEDS", "3,15,16,20,21,192").split(","):       # each of these found another fault once
        first, _, last = part.partition("-")
        yield from range(int(first), int(last or first) + 1)


for _seed in _seeds():
    setattr(AnyOrder, f"test_random_{_seed}", lambda self, seed=_seed: self.one(seed))


if __name__ == "__main__":
    unittest.main()
