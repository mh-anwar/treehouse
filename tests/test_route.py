"""Checks that run on another machine by themselves (lib/sbroute.py): what may move, when two runs count as the same,
when a far result is believed, and bringing files back. The far side is a stub: no network, no other machine.
    python3 -m unittest tests.test_route -v"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbtestenv  # noqa: F401,E402
import sbcheckq  # noqa: E402
import sbroute as r  # noqa: E402

SHIM = os.path.join(ROOT, "bin", "sharedbox-route-shim")


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(prefix="sbroute-")
        self.addCleanup(t.cleanup)
        self.home = os.path.realpath(t.name)
        self.root = os.path.join(self.home, "app")
        os.makedirs(self.root)
        subprocess.run(["git", "init", "-q", self.root], check=True)


class Kinds(Case):
    def test_commands(self):
        for cmd, want in {
                "npx tsc --noEmit": "pure", "cargo clippy": "pure", "go vet ./...": "pure", "npx eslint .": "pure",
                "npx eslint . --fix": None, "python3 -m unittest": "test", "pnpm exec vitest run": "test",
                "npx vitest run -u": None, "npx vitest --watch": None, "go test ./...": "test", "cargo build": None,
                "npm install": None, "npm publish": None, "npx playwright test": None, "python3 app.py -m unittest": None, "npx next build": None}.items():
            self.assertEqual(r.kind_of(cmd.split(), self.root), want, cmd)

    def test_a_script_moves_only_when_all_of_it_is_known(self):
        write(self.root + "/package.json", json.dumps({"scripts": {
            "typecheck": "tsc --noEmit", "test": "tsc -p . && vitest run", "test:db": "scripts/test-db.sh",
            "test:env": ". ./.env; vitest run", "test:pg": "docker compose up -d && vitest run", "lint": "eslint . --fix",
            "check": "npm run typecheck && npm test", "test:hook": "vitest run", "pretest:hook": "node seed.js",
            "lint:all": "eslint . --cache && node scripts/check-imports.mjs", "seed": "node scripts/check-in.mjs",
            "lint:x": "node scripts/deploy.mjs", "e2e": "playwright test",
            "loop": "npm run loop", "test:url": "DATABASE_URL=x vitest run"}}))
        for cmd, want in {"npm run typecheck": "pure", "npm test": "test", "pnpm check": "test", "npm run test:db": None,
                          "npm run test:env": None, "npm run test:pg": None, "npm run lint": None, "pnpm test:hook": None,
                          "npm run loop": None, "npm run test:url": None, "npm run nothing": None,
                          "pnpm lint:all": "pure", "pnpm seed": None, "pnpm lint:x": None, "pnpm e2e": None,
                          "pnpm vitest run a.test.ts": "test", "npm vitest run": None, "pnpm exec eslint .": "pure"}.items():
            self.assertEqual(r.kind_of(cmd.split(), self.root), want, cmd)

    def test_the_router_itself_is_no_check(self):
        """Its command line holds the check's: the queue must not stop it."""
        self.assertIsNone(sbcheckq.classify(
            ["python3", "-I", "/usr/lib/sharedbox/sharedbox-route", "run", "/bin/python3", "python3", "-m", "unittest"]))
        self.assertEqual(sbcheckq.classify(["python3", "-X", "dev", "-m", "pytest", "tests"]), "pytest")


class Stays(Case):
    def job(self, cmd, env=None):
        with mock.patch.object(r, "stdin_has_data", return_value=False):
            j = r.Job(cmd.split(), self.root, env or {}, self.home)
            return j.stay()

    def test_reasons(self):
        self.assertEqual(self.job("python3 -m pytest tests"), "")
        self.assertIn("outside", self.job("python3 -m pytest /srv/data"))
        self.assertIn("outside", self.job("python3 -m pytest ../other"))
        self.assertIn("outside", self.job("python3 -m pytest --rootdir=/srv/x"))
        write(self.root + "/app.py", "os.environ['DATABASE_URL']")
        self.assertEqual(self.job("python3 -m pytest", {"OTHER_URL": "x"}), "")
        self.assertIn("DATABASE_URL", self.job("python3 -m pytest", {"DATABASE_URL": "secret"}))
        self.assertNotIn("secret", self.job("python3 -m pytest", {"DATABASE_URL": "secret"}))

    def test_what_the_agents_program_was_given_is_not_the_projects(self):
        """T3 gives every agent a PORT and a sign-in: they kept every test of every project that says PORT here."""
        write(self.root + "/app.py", "os.environ['PORT'], os.environ['API_TOKEN']")
        env = {"PORT": "3773", "API_TOKEN": "t"}
        self.assertIn("API_TOKEN, PORT", self.job("python3 -m pytest", env))
        with mock.patch.object(r, "agent_env", return_value=dict(env)):
            self.assertEqual(self.job("python3 -m pytest", env), "")
            self.assertIn("(PORT)", self.job("python3 -m pytest", {**env, "PORT": "4000"}))

    def test_agent_env_is_read_from_the_nearest_agent(self):
        proc = os.path.join(self.home, "proc")
        for pid, comm, ppid, env in ((9, "bash", 8, "PORT=1"), (8, "claude", 7, "PORT=2\0A=b=c"), (7, "t3", 1, "PORT=3")):
            for name, text in (("comm", comm), ("cmdline", comm), ("stat", f"{pid} ({comm}) S {ppid} 0"), ("environ", env)):
                write(f"{proc}/{pid}/{name}", text)
        self.assertEqual(r.agent_env(9, proc), {"PORT": "2", "A": "b=c"})
        self.assertEqual(r.agent_env(7, proc), {})

    def test_a_server_the_project_names_or_a_changed_env_file_asks_for_a_new_comparison(self):
        write(self.root + "/conf.py", "URL = 'localhost:5432'")
        a = r.surroundings(self.root, ".", ports=set())
        self.assertEqual(a, r.surroundings(self.root, ".", ports={9999}))
        self.assertNotEqual(a, r.surroundings(self.root, ".", ports={5432}))
        write(self.root + "/.gitignore", "local.json\n")
        write(self.root + "/local.json", "{}")
        self.assertNotEqual(a, r.surroundings(self.root, ".", ports=set()), "the other machine never gets that file")
        os.unlink(self.root + "/local.json")
        write(self.root + "/.env", "A=1")
        b = r.surroundings(self.root, ".", ports=set())
        self.assertNotEqual(a, b)
        os.utime(self.root + "/.env", (1000, 1000))
        self.assertEqual(b, r.surroundings(self.root, ".", ports=set()), "another worktree's copy of the same file")
        write(self.root + "/.env", "A=2")
        self.assertNotEqual(b, r.surroundings(self.root, ".", ports=set()))
        self.assertEqual(r.surroundings(self.root, ".", "pure", ports={5432}), r.surroundings(self.root, ".", ports=set()),
                         "a type check asks no server")

    def test_other_dependencies_settings_or_readable_files_ask_for_a_new_comparison(self):
        write(self.root + "/.gitignore", "node_modules\ngen-data/\n.ui/\nlocal.json\ncoverage/\n")
        for n in ("package.json", "pnpm-lock.yaml", "eslint.config.mjs", "tsconfig.json", "local.json", "gen-data/a.json",
                  "node_modules/.pnpm/lock.yaml", ".ui/state.json", "coverage/a.json", "app.ts"):
            write(f"{self.root}/{n}", "1")
        a = r.surroundings(self.root, ".", ports=set())
        for n in ("package.json", "pnpm-lock.yaml", "eslint.config.mjs", "tsconfig.json", "local.json", "gen-data/a.json",
                  "node_modules/.pnpm/lock.yaml"):
            write(f"{self.root}/{n}", "2")
            self.assertFalse(r.known(r.surroundings(self.root, ".", ports=set()), a), n)
            write(f"{self.root}/{n}", "1")
        for n in ("app.ts", ".ui/state.json", "coverage/a.json"):      # copied, or written by tools all the time
            write(f"{self.root}/{n}", "2")
        self.assertEqual(r.surroundings(self.root, ".", ports=set()), a)

    def test_only_listed_variables_travel(self):
        env = {"CI": "1", "GH_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x", "PATH": os.environ["PATH"], "NPM_TOKEN": "x"}
        j = r.Job(["python3", "-m", "pytest"], self.root, env, self.home)
        self.assertEqual(j.request()["env"], {"CI": "1"})

    def test_the_fingerprint_is_the_projects_files(self):
        write(self.root + "/.gitignore", "cache\n")
        subprocess.run("git add . && git -c user.name=a -c user.email=a@example.net commit -qm x", shell=True, cwd=self.root,
                       check=True)
        a = r.fingerprint(self.root)
        write(self.root + "/cache", "written by a test run")     # changes the folder's own time, not the project
        os.utime(self.root, (1, 1))
        self.assertEqual(r.fingerprint(self.root), a)
        write(self.root + "/new", "1")
        self.assertNotEqual(r.fingerprint(self.root), a)

    def test_of_the_ignored_files_only_dependencies_and_generated_code_go(self):
        write(self.root + "/.gitignore", "node_modules\n.db-backups\n.claude\ndist\nnotes.txt\n*.d.ts\n")
        for n in ("a.py", "new.py", "node_modules/x/i.js", ".db-backups/dump.sql", ".claude/worktrees/b/node_modules/y.js",
                  "dist/a.js", "notes.txt", "next-env.d.ts"):
            write(f"{self.root}/{n}", "x")
        dst = self.home + "/copy"
        write(dst + "/notes.txt", "from before")
        rules = r.filters([], r.left_out(self.root))
        subprocess.run(["rsync", "-a", "--delete", *rules, self.root + "/", dst + "/"], check=True)
        got = sorted(os.path.relpath(os.path.join(d, f), dst) for d, _, fs in os.walk(dst) for f in fs)
        self.assertEqual(got, [".gitignore", "a.py", "dist/a.js", "new.py", "next-env.d.ts", "node_modules/x/i.js"])

    def test_a_huge_project_is_measured_before_it_is_copied(self):
        write(self.root + "/a", "x" * 1000)
        write(self.root + "/.env", "x" * 5000)
        run = r.Run(r.Job(["python3", "-m", "pytest"], self.root, {}, self.home), "oakbox", "oakbox", 9)
        self.addCleanup(run.close)
        self.assertEqual(run.size(), 1000)

    def test_secrets_are_not_copied(self):
        for n in (".env", "a/.env.local", "key.pem", ".npmrc", "id_ed25519", "app/credentials.json", "src/a.py",
                  "node_modules/x/index.js", ".git/config", ".env.example"):
            write(f"{self.root}/{n}", "x")
        dst = self.home + "/copy"
        subprocess.run(["rsync", "-a", *r.filters([".env.example"]), self.root + "/", dst + "/"], check=True)
        got = sorted(os.path.relpath(os.path.join(d, f), dst) for d, _, fs in os.walk(dst) for f in fs)
        self.assertEqual(got, [".env.example", "node_modules/x/index.js", "src/a.py"])


class Compare(unittest.TestCase):
    def test_times_order_and_colours_dont_matter(self):
        a = " ✓ a.test.ts (3 tests) 12ms\n ✓ b.test.ts (1 test) 9ms\n Tests  4 passed (4)\n Duration  1.2s\n"
        b = "\x1b[32m ✓ b.test.ts (1 test) 31ms\x1b[0m\n ✓ a.test.ts (3 tests) 4ms\n Tests  4 passed (4)\n Duration  3.4s\n"
        self.assertEqual(r.compare("test", (0, a), (0, b)), "")

    def test_what_matters(self):
        ok = "Ran 10 tests in 1.2s\n\nOK\n"
        self.assertIn("exit code", r.compare("test", (0, ok), (1, ok)))
        self.assertTrue(r.compare("test", (0, ok), (0, "Ran 10 tests in 1s\n\nOK (skipped=3)\n")))
        self.assertTrue(r.compare("test", (0, ok), (0, "Ran 9 tests in 1s\n\nOK\n")))
        self.assertTrue(r.compare("test", (1, "FAIL: test_a (t.A)\nRan 2 tests\n"), (1, "FAIL: test_b (t.A)\nRan 2 tests\n")))
        self.assertTrue(r.compare("pure", (1, "a.ts(1,2): error TS1\n"), (1, "a.ts(1,3): error TS1\n")))
        self.assertTrue(r.compare("test", (0, "all fine"), (0, "all good")), "no counts: the whole output counts")

    def test_only_so_much_output_is_kept(self):
        t = r.Tail()
        for _ in range(40):
            t.add(b"x" * (1 << 18))
        self.assertLessEqual(t.size, r.OUT_MAX + (1 << 18))
        self.assertTrue(r.compare("pure", (0, t.text()), (0, t.text())), "never called the same")
        h = r.Held()
        h.write = lambda *a: None
        for _ in range(40):
            h(b"o", b"x" * (1 << 18))
        self.assertTrue(h.flowing and not h.parts)

    def test_a_passed_file_named_on_one_side_only(self):
        def out(files, tests, slow=""):
            return f"{slow}\n Test Files  {files} passed ({files})\n      Tests  {tests} passed ({tests})\n   Duration  9.51s\n"
        slow = " ✓ tests/task.test.ts (4 tests) 512ms\n"
        self.assertEqual(r.compare("test", (0, out(31, 395)), (0, out(31, 395, slow))), "", "it was only slower there")
        self.assertTrue(r.compare("test", (0, out(31, 395)), (0, out(30, 391, slow))), "another number of tests")
        failed = " Test Files  1 failed | 30 passed (31)\n      Tests  1 failed | 394 passed (395)\n"
        self.assertTrue(r.compare("test", (1, failed), (1, slow + failed)), "with failures every line counts")

    def test_a_busy_machine_doesnt_spoil_the_comparison(self):
        note = "[treehouse] 3 checks already run on birchbox; this cargo check waits its turn (#7 in line) and starts by itself.\n"
        self.assertEqual(r.compare("pure", (0, note + "a.ts ok\n"), (0, "a.ts ok\n")), "")
        self.assertIn("a.ts", r.compare("pure", (0, note + "a.ts ok\n"), (0, "a.ts bad\n")))
        rec = {}
        r.timed(rec, 100, note)
        self.assertEqual((rec, r.usual(rec)), ({"crowded": [100]}, 100))
        load, r.LOAD = r.LOAD, 0.1
        try:
            r.timed(rec, 10, "ok")
        finally:
            r.LOAD = load
        self.assertEqual(r.usual(rec), 10, "its time with room counts once it is known")

    def test_choose(self):
        def row(name, score, ok=True):
            return {"name": name, "score": score, "ok": ok, "here": name == "oakbox"}
        rows = [row("oakbox", 7.0), row("birchbox", 6.5), row("elmbox", 20.0)]
        tied = [row("oakbox", 7), row("elmbox", 9), row("birchbox", 9)]
        self.assertEqual(r.choose(tied, ["elmbox", "birchbox"], "oakbox"), "birchbox")
        self.assertEqual(r.choose(rows, ["birchbox"], "oakbox"), "birchbox", "known faster and free: goes, idle here or not")
        self.assertEqual(r.choose([row("oakbox", 7.0), row("birchbox", 2.0)], ["birchbox"], "oakbox"), "oakbox")
        self.assertEqual(r.choose([row("oakbox", 0.5), row("birchbox", 2.0)], ["birchbox"], "oakbox"), "birchbox")
        self.assertEqual(r.choose([row("oakbox", 0.5), row("birchbox", 9.0, False)], ["birchbox"], "oakbox"), "oakbox")

    def test_comparison_never_copies_after_all_links_fail_the_speed_check(self):
        rows = [{"name": n, "dest": n, "score": 4, "here": False, "ok": True} for n in ("oakbox", "elmbox")]
        mem = mock.Mock()
        mem.command.return_value = {}
        with tempfile.TemporaryDirectory() as mem.dir, mock.patch.object(r, "Job"), mock.patch.object(r, "freeze") as freeze, \
                mock.patch.object(r, "rooms", return_value=(rows, "here")), mock.patch.object(r, "quick_link", return_value=False) as link:
            result = r.learn({"cwd": os.getcwd(), "argv": [], "around": []}, mem.dir, mem)
            self.assertIn("fast enough", result["why"])
            self.assertEqual([c.args[1] for c in link.call_args_list], ["elmbox", "oakbox"])
            freeze.assert_not_called()

    def test_believe(self):
        self.assertEqual(r.believe("test", {}, "x", 0, "5 passed"), "")
        self.assertTrue(r.believe("test", {}, "x", 1, "1 failed"), "a failure there is confirmed here")
        self.assertEqual(r.believe("test", {"fails_agree": 2}, "x", 1, "1 failed"), "")
        self.assertTrue(r.believe("test", {"fails_agree": 9}, "x", 137, ""))
        self.assertTrue(r.believe("test", {}, "x", 0, "5 passed | 2 skipped"))
        self.assertEqual(r.believe("test", {"skips": {"x": 2}}, "x", 0, "5 passed | 2 skipped"), "")
        self.assertTrue(r.believe("pure", {}, "x", 2, "error TS1"), "a file the copy lacks would look like this")
        self.assertEqual(r.believe("pure", {"fails_agree": 2}, "x", 2, "error TS1: 3 skipped"), "")
        lost = "a.ts(1,1): error TS2307: Cannot find module './local'"
        self.assertTrue(r.believe("pure", {"fails_agree": 9}, "x", 2, lost), "the copy may lack it")
        self.assertEqual(r.believe("pure", {"fails_agree": 9, "missing": r.missing(lost)}, "x", 2, lost), "", "it's missing here too")
        self.assertTrue(r.believe("pure", {}, "x", 127, "not found"))

    def test_usable(self):
        now = time.time()
        rec = {"here": [20, 22], "machines": {"oakbox": {"clean": True, "at": now, "around": ["a", "b"], "s": 9}}}
        self.assertTrue(r.usable(rec, "oakbox", ["a"], now) and r.usable(rec, "oakbox", [], now), "nothing here that wasn't then")
        self.assertFalse(r.usable(rec, "oakbox", ["a", "c"], now), "something new is here")
        self.assertFalse(r.usable(rec, "oakbox", ["a"], now + 8 * 86400), "an old comparison")
        self.assertFalse(r.usable(rec, "birchbox", ["a"], now), "never compared there")
        rec["machines"]["oakbox"]["s"] = 21
        self.assertFalse(r.usable(rec, "oakbox", ["a"], now), "not sooner")

    def test_one_worktrees_comparison_counts_for_the_others(self):
        now = time.time()

        def after(old, around, clean=True, **more):
            return r.noted(old, dict({"clean": clean, "at": now, "around": around, "why": "" if clean else "differs", "s": 5}, **more))

        def state(m, around):
            rec = {"here": [20], "machines": {"oakbox": m}}
            return r.usable(rec, "oakbox", around, now), r.tried(rec, "oakbox", around, now)
        first = after(None, ["env", "logs"])
        self.assertEqual(state(first, ["env"])[0], True)
        self.assertEqual(state(first, ["env", "slots"]), (False, False), "compared once with the new thing here")
        both = after(first, ["env", "slots"])
        self.assertTrue(state(both, ["env", "logs", "slots"])[0])
        other = after(first, ["env", "db"], clean=False)
        self.assertEqual((state(other, ["env"])[0], state(other, ["env", "db"])), (True, (False, True)), "only where the db is")
        gone = after(first, ["env"], clean=False)
        self.assertEqual((state(gone, ["env"]), state(gone, ["env", "logs"])), ((False, True), (False, True)), "not dependable")
        away = after(first, ["env"], clean=False, lost=True)
        self.assertEqual(state(away, ["env"]), (False, True))
        self.assertTrue(state(after(away, ["env"]), ["env", "logs"])[0], "a machine that was away knows what it knew")


class MergeBack(Case):
    def merge(self, changed, new):
        stage = self.home + "/stage"
        for n, t in new.items():
            write(f"{stage}/{n}", t)
        return r.merge_back(self.root, stage, changed)

    def read(self, n):
        with open(f"{self.root}/{n}") as f:
            return f.read()

    def test_changed_new_and_deleted_files(self):
        write(self.root + "/a", "old")
        write(self.root + "/gone", "x")
        was = {n: r.stamp(f"{self.root}/{n}") for n in ("a", "gone")}
        kept = self.merge([{"p": "a", "was": was["a"], "now": [3, 1]}, {"p": "out/new", "was": None, "now": [1, 1]},
                           {"p": "gone", "was": was["gone"], "now": None}], {"a": "new", "out/new": "n"})
        self.assertEqual((kept, self.read("a"), self.read("out/new")), ([], "new", "n"))
        self.assertFalse(os.path.exists(self.root + "/gone"))

    def test_a_file_changed_here_meanwhile_is_never_overwritten_or_deleted(self):
        for n in ("a", "gone", "made"):
            write(f"{self.root}/{n}", "mine, newer")
        kept = self.merge([{"p": "a", "was": [3, 1], "now": [6, 2]}, {"p": "gone", "was": [1, 1], "now": None},
                           {"p": "made", "was": None, "now": [6, 2]}], {"a": "theirs", "made": "theirs"})
        self.assertEqual(kept, ["a", "made"])
        self.assertEqual([self.read(n) for n in ("a", "gone", "made", "a.treehouse-remote")], ["mine, newer"] * 3 + ["theirs"])

    def test_a_report_that_was_not_copied_is_replaced_unless_it_is_newer(self):
        write(self.root + "/coverage/old", "last time")
        os.utime(self.root + "/coverage/old", (1000, 1000))
        write(self.root + "/coverage/new", "just now, here")
        write(self.home + "/stage/coverage/old", "from there")
        write(self.home + "/stage/coverage/new", "from there")
        kept = r.merge_back(self.root, self.home + "/stage", [{"p": "coverage/old", "was": None, "now": [1, 1]},
                            {"p": "coverage/new", "was": None, "now": [1, 1]}], ["coverage/"], 2000)
        self.assertEqual((kept, self.read("coverage/old"), self.read("coverage/new")),
                         (["coverage/new"], "from there", "just now, here"))

    def test_nothing_lands_outside_the_project(self):
        os.symlink(self.home, self.root + "/link")
        for bad in ("../x", "/etc/x", ".git/hooks/pre-commit", "link/x", "a/../../x", ""):
            self.assertEqual(r.inside(self.root, bad), "", bad)


class Copying(Case):
    """What a copy kept from an earlier run holds after the next one, with the real rsync."""

    def fill(self, src, other):
        class Here(r.Run):
            def __init__(self):
                self.job = type("J", (), {"root": src, "links": lambda s: []})()
                self.src, self.rules, self.copy_s, self.dest, self.base, self.other = src, r.filters([]), 60, "", "", other

            def rsync(self, *args, timeout):
                *opts, a, b = args
                subprocess.run(["rsync", "-a", *opts, a, b.replace(":/tree/", far)], check=True)
        far = self.home + "/far/"
        os.makedirs(far, exist_ok=True)
        Here().copy()
        return far

    def test_another_worktrees_files_never_stay(self):
        a, b = self.home + "/a", self.home + "/b"
        for d, text, ns in ((a, "ver=1", 100), (b, "ver=2", 900_000_000)):
            write(d + "/v.py", text)
            write(d + "/same.py", text)
            write(d + "/node_modules/x/i.js", text)
            os.utime(d + "/v.py", ns=(0, 10**18 + ns))
            os.utime(d + "/same.py", ns=(0, 10**18))        # equal to the nanosecond, too
        far = self.fill(a, True)
        write(far + "__pycache__/v.pyc", "made there from a")
        write(far + "target/debug/x", "made there from a")
        self.fill(a, False)
        self.assertTrue(os.path.exists(far + "__pycache__/v.pyc"), "the same folder keeps its caches")
        self.fill(b, True)
        for n in ("v.py", "same.py", "node_modules/x/i.js"):
            with open(far + n) as f:
                self.assertEqual(f.read(), "ver=2", n)
        self.assertFalse(os.path.exists(far + "__pycache__") or os.path.exists(far + "target"))

    def test_nested_cargo_builds_stay(self):
        write(self.root + "/.gitignore", "target/\n")
        for n in ("src-tauri/target/debug/big", "src-tauri/main.rs"):
            write(f"{self.root}/{n}", "x")
        write(self.home + "/far/src-tauri/target/debug/there", "x")
        run = r.Run(type("J", (), {"root": self.root})(), "oakbox", "", 60)
        subprocess.run(["rsync", "-a", "--delete", *run.rules, self.root + "/", self.home + "/far/"], check=True)
        run.close()
        self.assertEqual(sorted(os.listdir(self.home + "/far/src-tauri/target/debug")), ["there"])
        self.assertTrue(os.path.exists(self.home + "/far/src-tauri/main.rs"))

    def test_a_long_comparison_holds_up_only_its_own_machine(self):
        mem = r.Memory(self.home)
        with contextlib.ExitStack() as a, contextlib.ExitStack() as b:
            a.held, b.held = {}, {}
            self.assertTrue(r.learn_lock(mem, "oakbox", a))
            self.assertFalse(r.learn_lock(mem, "oakbox", b))
            self.assertTrue(r.learn_lock(mem, "elmbox", b))

    def test_an_edit_during_a_comparison_doesnt_reach_it(self):
        write(self.root + "/.gitignore", "node_modules\n.env\n")
        write(self.root + "/a.ts", "as it was")
        write(self.root + "/.env", "SECRET=1")
        write(self.root + "/sub/node_modules/x/i.js", "dep")
        job, to = type("J", (), {"root": self.root})(), self.home + "/frozen"
        os.makedirs(to)
        d = {"print": r.fingerprint(self.root)}
        self.assertEqual(r.freeze(job, d, to), "")
        with open(self.root + "/a.ts", "w") as f:
            f.write("edited")
        with open(to + "/a.ts") as f:
            self.assertEqual(f.read(), "as it was")
        self.assertTrue(os.path.samefile(to + "/sub/node_modules/x/i.js", self.root + "/sub/node_modules/x/i.js"))
        self.assertFalse(os.path.exists(to + "/.env"))
        self.assertTrue(r.freeze(job, dict(d), self.home + "/late"), "edited before it could be set aside")

    def test_an_edit_within_the_same_second_is_copied(self):
        a = self.home + "/a"
        for text, ns in (("ver=1", 100), ("ver=2", 900_000_000)):
            write(a + "/v.py", text)
            os.utime(a + "/v.py", ns=(0, 10**18 + ns))
            far = self.fill(a, False)
        with open(far + "v.py") as f:
            self.assertEqual(f.read(), "ver=2")

    def test_cargo_starts_over_after_an_edit_made_during_the_last_run(self):
        ended = self.home + "/ended"
        self.assertTrue(r.stale({"a": [1, 5]}, {"a": [1, 6]}, ended), "nobody knows when the last run ended")
        write(ended, "")
        now = time.time_ns()
        self.assertFalse(r.stale({"a": [1, 5]}, {"a": [1, 5]}, ended))
        self.assertTrue(r.stale({"a": [1, 5]}, {"a": [1, now - 10**10]}, ended))
        self.assertFalse(r.stale({"a": [1, 5]}, {"a": [1, now + 10**11]}, ended))
        self.assertTrue(r.stale({"a": [1, 5]}, {}, ended))

    def test_which_copy(self):
        req = {"project": "p", "name": "p", "root": "/w/a"}
        self.assertEqual(r.slot(req, self.home)[2], "it has no copy of this project")
        rel, lock, last = r.slot(dict(req, fresh=True), self.home)
        self.assertIsNone(last)
        self.assertEqual(r.slot(req, self.home)[2], r.BUSY, "a comparison is filling it")
        write(f"{self.home}/{rel}/filled", "/w/b")
        self.assertEqual(r.slot(req, self.home)[2], r.BUSY)
        lock.close()
        rel, lock, last = r.slot(req, self.home)
        lock.close()
        self.assertEqual(last, "/w/b")


FAR = r'''
# stands in for ssh: the far side of one run, as FAR says
import json, os, sys, time
def frame(k, b=b""): os.write(1, k + len(b).to_bytes(4, "big") + b)
sys.stdin.readline(); how = os.environ["FAR"]
if how == "down": sys.stderr.write("ssh: connect: No route to host\n"); sys.exit(255)
if how == "busy": print(json.dumps({"ok": False, "why": "its copies of this project are busy"}), flush=True); sys.exit(0)
print(json.dumps({"ok": True, "base": "x"}), flush=True); sys.stdin.readline()
print(json.dumps({"ok": True}), flush=True)
frame(b"o", b"from there: 5 passed\n")
if how == "dies": sys.exit(0)
if how == "hangs": time.sleep(30)
if how == "killed": frame(b"x", b'{"rc": null}'); sys.exit(0)
frame(b"x", json.dumps({"rc": 1 if how == "fails" else 0, "changed": []}).encode()); sys.stdin.read()
'''


class WholeRun(Case):
    """`sharedbox-route` from the shim's call to the exit code, with a stub in place of ssh and rsync."""

    def setUp(self):
        super().setUp()
        self.bin = self.home + "/bin"
        write(self.bin + "/ssh", f"#!{sys.executable}" + FAR, 0o755)
        write(self.bin + "/python3", '#!/bin/sh\necho "from here: 5 passed"; echo run >> "$HERE"; exit ${RC:-0}\n', 0o755)
        write(self.root + "/t.py", "")
        self.here = self.home + "/here"

    def go(self, far, rsync=0, rc=0, clean=True, keep=False, full=None):
        """(exit code, output, how often it ran here)"""
        write(self.bin + "/rsync", "#!/bin/sh\nexec sleep 30\n" if rsync == "slow" else f"#!/bin/sh\nexit {rsync}\n", 0o755)
        write(self.here, "")
        pressure = {} if full is None else {"full": full}
        code = f"""
import os, sys, time
sys.path.insert(0, {os.path.join(ROOT, 'lib')!r})
import pwd, sbroute as r, sbcommon as sb
sb.read_psi = lambda kind, **kw: {pressure!r}
r.agent_env, r.listening = dict, set
class P:
    pw_dir, pw_name, pw_uid = {self.home!r}, "alice", os.getuid()
pwd.getpwuid = lambda u: P
sb.load_config = lambda *a: {{"ROUTE_CHECKS": "pure test"}}
sb.boxes = lambda cfg: {{"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}}
r.rooms = lambda cfg, job, mem: ([dict(name="birchbox", here=True, ok=True, score=0.5, dest=""),
                                  dict(name="oakbox", here=False, ok=True, score=9.0, dest="oakbox")], "birchbox")
argv, r.COPY_MIN = ["python3", "-m", "pytest"], 1.0
job = r.Job(argv, os.getcwd(), dict(os.environ), P.pw_dir)
r.Memory(P.pw_dir).command(job.key, lambda c: {keep} or c.update(here=[{6.0 if rsync == "slow" else 30.0}], machines={{"oakbox": dict(
    clean={clean}, at=time.time(), around=r.surroundings(job.root, "."), s=5.0)}}))
r.main_run([{self.bin + '/python3'!r}, "-m", "pytest"], argv)
"""
        env = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"], FAR=far, HERE=self.here, RC=str(rc),
                   XDG_RUNTIME_DIR=self.home)
        for k in ("TREEHOUSE_ROUTED", "SHAREDBOX_REMOTE"):
            env.pop(k, None)
        if getattr(self, "start", None):
            return self.start([sys.executable, "-c", code], env)
        if getattr(self, "reader", False):      # `CMD | head` that has already closed its end
            r_, w_ = os.pipe()
            os.close(r_)
            p = subprocess.run([sys.executable, "-c", code], cwd=self.root, env=env, stdin=subprocess.DEVNULL, timeout=60,
                               stdout=w_, stderr=subprocess.PIPE, text=True)
            os.close(w_)
        else:
            p = subprocess.run([sys.executable, "-c", code], cwd=self.root, env=env, stdin=subprocess.DEVNULL, timeout=60,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        with open(self.here) as f:
            return p.returncode, p.stdout, len(f.readlines())

    def test_disk_stalls_keep_the_check_local_without_forgetting_a_good_comparison(self):
        rc, out, here = self.go("ok", rc=9, full=25)
        self.assertEqual((rc, here), (9, 1), out)
        rc, out, here = self.go("ok", rc=9, keep=True)  # missing pressure data allows normal routing
        self.assertEqual((rc, here), (0, 0), out)
        self.assertIn("from there", out)
        self.assertIn("ran on oakbox", out)

    def test_a_stall_during_the_check_skips_the_background_project_walk(self):
        job = r.Job(["python3", "-m", "pytest"], self.root, {}, self.home)
        for full, expected in ((24, True), (25, False)):
            with self.subTest(full=full), mock.patch.object(r, "run_here", return_value=(3, "", r.MIN_S)), \
                    mock.patch.object(r.sb, "read_psi", return_value={"full": full}), \
                    mock.patch.object(r, "wrote", side_effect=OSError) as walk:
                self.assertEqual(r.run_and_learn(job, r.Memory(self.home), [], {}, []), 3)
                self.assertEqual(walk.called, expected)

    def test_every_way_it_can_go_wrong_ends_with_this_machines_answer(self):
        for far, rsync in (("down", 0), ("busy", 0), ("dies", 0), ("killed", 0), ("ok", 12), ("fails", 0)):
            for want in (0, 3):
                with self.subTest(far=far, rsync=rsync, rc=want):
                    rc, out, here = self.go(far, rsync=rsync, rc=want)
                    self.assertEqual((rc, here), (want, 1), out)
                    self.assertNotIn("from there", out)
                    self.assertEqual(out.count("from here"), 1)

    def test_a_reader_that_has_enough_doesnt_start_it_again(self):
        for far, clean, want in (("ok", True, 0), ("ok", False, 1)):
            with self.subTest(clean=clean):
                self.reader = True
                self.assertEqual(self.go(far, clean=clean)[2], want)

    def test_stopped_while_it_runs_there_it_passes_on_what_it_printed(self):
        def start(argv, env):
            p = subprocess.Popen(argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            time.sleep(3)
            p.terminate()
            return p.communicate(timeout=20)[0], p.returncode
        self.start = start
        self.assertEqual(self.go("hangs"), (b"from there: 5 passed\n", 128 + 15))

    def test_a_non_blocking_output_with_a_slow_reader_gets_everything(self):
        write(self.bin + "/python3", '#!/bin/sh\nhead -c 3000000 /dev/zero; echo\n', 0o755)

        def start(argv, env):
            r_, w_ = os.pipe()
            os.set_blocking(w_, False)
            p = subprocess.Popen(argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=w_, stderr=subprocess.PIPE)
            os.close(w_)
            time.sleep(2)
            with open(r_, "rb") as f:
                n = len(f.read())
            _, errors = p.communicate(timeout=20)
            return n, p.returncode, errors
        self.start = start
        self.assertEqual(self.go("ok", clean=False), (3000001, 0, b""))

    def test_the_reason_a_command_stayed_is_kept(self):
        def last():
            with open(self.home + "/.sharedbox/route/state.json") as f:
                return next(iter(json.load(f)["commands"].values())).get("last")
        self.go("ok", clean=False)
        self.assertEqual(last(), "it takes only 0 s here")
        write(self.root + "/app.py", "os.environ['ODD_NAME']")
        with mock.patch.dict(os.environ, ODD_NAME="secret-value"):
            self.go("ok", clean=False)
        self.assertIn("ODD_NAME", last())
        self.assertNotIn("secret-value", last())

    def test_a_comparison_that_didnt_happen_says_why(self):
        mem, job = r.Memory(self.home), ["python3", "-m", "pytest"]
        out = io.StringIO()
        with mock.patch.object(r.pwd, "getpwuid", return_value=type("P", (), {"pw_dir": self.home})), \
                mock.patch.object(r.os, "nice"), contextlib.redirect_stdout(out):
            for broken, want in ((None, "no other machine has room"), (OSError("x"), "the comparison broke off (OSError)")):
                write(self.home + "/learn.json", json.dumps({"argv": job, "cwd": self.root}))
                with mock.patch.object(r, "learn", side_effect=broken, return_value={"why": want}):
                    with contextlib.suppress(OSError):
                        r.main_learn(self.home + "/learn.json")
                self.assertEqual(next(iter(mem.read()["commands"].values()))["last"], want)
            r.cmd_route({"ROUTE_CHECKS": "test"}, self.home, type("A", (), {"op": "status", "json": False}))
        self.assertIn("last time it stayed: the comparison broke off", out.getvalue())

    def test_a_lost_run_is_not_tried_there_again_at_once(self):
        for far, clean in (("dies", False), ("busy", True)):
            with self.subTest(far=far):
                self.go(far)
                with open(self.home + "/.sharedbox/route/state.json") as f:
                    rec = next(iter(json.load(f)["commands"].values()))
                self.assertEqual(rec["machines"]["oakbox"]["clean"], clean)

    def test_one_slow_copy_is_forgiven_two_are_not(self):
        for clean in (True, False):
            self.assertEqual(self.go("ok", rsync="slow", keep=not clean)[2], 1)
            with open(self.home + "/.sharedbox/route/state.json") as f:
                rec = next(iter(json.load(f)["commands"].values()))
            self.assertEqual(rec["machines"]["oakbox"]["clean"], clean)
            self.assertIn(r.SLOW, rec["lost"]["why"])

    def test_a_command_that_gave_another_answer_there_stays(self):
        rc, out, here = self.go("ok", rc=3, clean=False)
        self.assertEqual((rc, here), (3, 1), out)
        self.assertNotIn("from there", out)


class Shim(Case):
    def run_shim(self, *argv, **env):
        d, real, lib = self.home + "/route-bin", self.home + "/real", self.home + "/lib"
        os.makedirs(d, exist_ok=True)
        if not os.path.lexists(d + "/npm"):
            os.symlink(SHIM, d + "/npm")
        write(real + "/npm", '#!/bin/sh\necho "real $*"\nexit 4\n', 0o755)
        write(lib + "/sharedbox-route", '#!/bin/sh\necho "route $*"\n', 0o755)
        e = {"PATH": f"{d}:{real}:{os.environ['PATH']}", "SHAREDBOX_LIB": lib, **env}
        p = subprocess.run([d + "/npm", *argv], env=e, capture_output=True, text=True)
        return p.returncode, p.stdout.strip()

    def test_checks_go_to_the_router_and_everything_else_is_the_real_program(self):
        self.assertEqual(self.run_shim("test"), (0, f"route run {self.home}/real/npm npm test"))
        self.assertEqual(self.run_shim("install", "a b"), (4, "real install a b"))
        for k, v in (("TREEHOUSE_ROUTE", "local"), ("TREEHOUSE_ROUTED", "1"), ("SHAREDBOX_REMOTE", "1")):
            self.assertEqual(self.run_shim("test", **{k: v}), (4, "real test"), k)


    def test_a_nix_build_whose_machine_vanished_runs_again_once(self):
        d, jobs, n = self.home + "/route-bin", self.home + "/jobs.json", self.home + "/n"
        os.makedirs(d)
        os.symlink(SHIM, d + "/nix")
        inside = ["develop", "-c", "npm", "run", "build"]     # someone's own command: never started twice
        for lost, rc, runs, args in (("yes", 1, 2, ["build", ".#x"]), ("no", 1, 1, ["build", ".#x"]),
                                     ("yes", 0, 1, ["build", ".#x"]), ("yes", 1, 1, inside),
                                     ("yes", 1, 2, ["-L", "build", "--argstr", "run", "x"]), ("yes", 1, 2, ["flake", "check"]),
                                     ("yes", 1, 1, ["flake", "update"])):
            write(n, "")
            write(jobs, '{"jobs": [], "lost": {}, "dropped": 0}')
            write(self.home + "/real/nix", f"""#!/bin/sh
echo x >> {n}
[ {lost} = yes ] && printf '{{"jobs": [], "lost": {{}}, "dropped": %s}}' "$(date +%s)" > {jobs}
[ "$(wc -l < {n})" -gt 1 ] && exit 0
exit {rc}
""", 0o755)
            p = subprocess.run([d + "/nix", *args], capture_output=True, text=True, env={
                "PATH": f"{d}:{self.home}/real:{os.environ['PATH']}", "TREEHOUSE_NIX_JOBS": jobs})
            with open(n) as f:
                self.assertEqual((len(f.readlines()), p.returncode), (runs, 0 if runs == 2 else rc), (lost, rc, p.stderr))

    def test_it_never_calls_itself(self):
        """NixOS answers /usr/bin/python3 with the first python3 on PATH: the shim, asked under another name."""
        d, lib, usr = self.home + "/route-bin", self.home + "/lib", self.home + "/usr"
        for p in (d, usr):
            os.makedirs(p)
        with open(SHIM) as shim:
            write(usr + "/python3", shim.read(), 0o755)      # the same program, but not the same file
        os.symlink(SHIM, d + "/python3")
        write(self.home + "/real/python3", '#!/bin/sh\necho "real $*"\n', 0o755)
        write(lib + "/sharedbox-route", f'#!/bin/sh\nexec {usr}/python3 -I "$0" "$@"\n', 0o755)
        p = subprocess.run([d + "/python3", "-m", "unittest"], capture_output=True, text=True, timeout=10, env={
            "PATH": f"{d}:{self.home}/real:{os.environ['PATH']}", "SHAREDBOX_LIB": lib})
        self.assertEqual(p.stdout.strip(), f"real -I {lib}/sharedbox-route run {self.home}/real/python3 python3 -m unittest")


class SessionShell(Case):
    """What a Claude Code session's shell gets at its start (CLAUDE_ENV_FILE)."""

    def env_file(self, cfg):
        f = os.path.join(self.home, "env.sh")
        r.session_path(cfg, self.home, env={"CLAUDE_ENV_FILE": f}, shims=self.root)
        with open(f) as h:
            return f, h.read()

    def test_a_paused_check_is_waited_for(self):
        f, _ = self.env_file({})
        # what the check queue does to a check that waits its turn: SIGSTOP, later SIGCONT
        check = os.path.join(self.home, "check.sh")
        write(check, "(sleep 0.5; kill -CONT $$) &\nkill -STOP $$\necho finished\nexit 3\n")
        out = subprocess.run(["bash", "-c", f"set -o monitor; . {f}; bash {check}; echo rc=$?"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=20).stdout
        self.assertEqual(out.split(), ["finished", "rc=3"])

    def test_shims_only_where_checks_move(self):
        self.assertNotIn("PATH", self.env_file({"ROUTE_CHECKS": "pure test"})[1])     # no other machine
        both = self.env_file({"ROUTE_CHECKS": "pure test", "BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"})[1]
        self.assertIn(f'export PATH="{self.root}:$PATH"', both)


class FarSide(unittest.TestCase):
    REQ = {"v": r.PROTO, "name": "app", "project": "birchbox:/home/alice/app/.git", "root": "/home/alice/app", "sub": ".",
           "links": [], "home": "/home/alice", "user": "alice", "uid": 1000, "host": "birchbox", "argv": ["npm", "test"],
           "tools": {}, "env": {"CI": "1", "LD_PRELOAD": "/x"}}

    def test_requests_are_checked(self):
        self.assertTrue(r.check_request(self.REQ))
        for k, v in (("v", 99), ("name", "../x"), ("root", "/etc"), ("root", "/nix/store/x"), ("root", "/home/a/../b"),
                     ("sub", "../x"), ("user", "a b"), ("argv", []), ("links", ["rel"])):
            self.assertFalse(r.check_request(dict(self.REQ, **{k: v})), (k, v))

    def test_the_sandbox(self):
        env = r.far_env(self.REQ, {"PATH": "/home/bob/.local/bin:/usr/bin", "GH_TOKEN": "x"}, "/home/bob")
        self.assertEqual(env["PATH"], "/home/alice/.local/bin:/usr/bin")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("LD_PRELOAD", env)
        a = r.sandbox_argv(self.REQ, "/home/bob/.sharedbox/mirror/app-1", "/home/bob", env)
        self.assertEqual(a[0], "pasta")
        self.assertIn("--clearenv", a)
        rw = [a[i + 1] for i, x in enumerate(a) if x == "--bind"]
        self.assertTrue(all(p.startswith("/home/bob/.sharedbox/mirror/app-1/") for p in rw), rw)
        self.assertNotIn("/run/user", " ".join(a))


if __name__ == "__main__":
    unittest.main()
