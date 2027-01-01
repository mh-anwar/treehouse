"""lib/sbsuite.py: which commands are whole suites, which agents are helpers, told once, off switches, and that the hook
never gets in a command's way."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbsuite  # noqa: E402

GUARD = os.path.join(ROOT, "lib", "sharedbox-cmd-guard")
WHOLE = ["npm test", "npm t", "npm run test -- --run", "pnpm -C web test", "bun test", "yarn test:all --silent",
         "npx vitest run", "npx vitest run --reporter=dot 2>&1 | tail -20", "pnpm exec vitest run --reporter dot", "pnpm vitest run",
         "node_modules/.bin/jest --ci --maxWorkers 4", "npx playwright test --workers=2", "node --test",
         "python3 -m unittest", "python3 -m unittest discover -s tests -q", "python -m unittest discover tests",
         ".venv/bin/python -m pytest -q", "pytest -x -q tests/", "uv run --frozen --with pytest pytest -n auto tests",
         "cargo test --workspace --no-fail-fast", "cargo +nightly test -- --nocapture", "cargo nextest run", "go test ./... -race",
         "heavy -m 8G -- npm test > /tmp/out.log 2>&1", "CI=1 npm test && git push", "git status; npm test\necho done",
         "cd web && npm test", "make test"]
PARTIAL = ["npx vitest run src/a.test.ts", "npx vitest run -t 'adds'", "npx vitest related src/a.ts", "npx vitest run --changed",
           "npx vitest run --project unit", "npm test -- src/a.test.ts", "npm run test:unit", "npm run test -w web", "pnpm --filter web test",
           "bun test a.test.ts", "npx playwright test login.spec.ts", "npx playwright test --grep login", "pytest tests/test_a.py", "pytest -k name",
           "pytest --lf", "pytest $FILES", "python3 -m unittest tests.test_a", "python3 -m unittest discover -s tests -p 'test_a*'",
           "python3 -m unittest discover -s lib/x", "cargo test parses", "cargo test -p core", "cargo test --lib", "go test", "go test ./pkg/...",
           "go test ./... -run TestA", "npx vitest --version", "npm run build", "echo npm test", "git commit -m 'npm test'",
           "grep -rn 'npm test' docs", "npm test 'unclosed", "npx vitest list", "make test-unit", "ls tests", "# run npm test\nls",
           "TREEHOUSE_SUITE_NOTE=off npm test", "ssh far 'npm test'", "npx vitest run --watch", "pytest --collect-only"]


class Suites(unittest.TestCase):
    def test_whole(self):
        for c in WHOLE:
            self.assertTrue(sbsuite.suite_dir(c, "/x"), c)

    def test_partial_or_unclear(self):
        for c in PARTIAL:
            try:
                self.assertIsNone(sbsuite.suite_dir(c, "/x"), c)
            except ValueError:      # can't be read: the hook says nothing
                pass

    def test_folder(self):
        self.assertEqual(sbsuite.suite_dir("cd web && npm test", "/x"), "/x/web")
        self.assertEqual(sbsuite.suite_dir("cd /y; npm test", "/x"), "/y")


class Hook(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home, self.repo = t.name, os.path.join(t.name, "app")
        subprocess.run(["git", "init", "-q", self.repo], check=True)

    def run_hook(self, cmd="npm test", agent=None, cwd=None, session="s1", **env):
        ev = {"tool_name": "Bash", "session_id": session, "cwd": cwd or self.repo, "tool_input": {"command": cmd}}
        if agent:
            ev["agent_id"] = agent
        r = subprocess.run([GUARD], input=json.dumps(ev), capture_output=True, text=True, timeout=10,
                           env={"PATH": os.environ["PATH"], "HOME": self.home, **env})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout else None

    def threads(self, **payloads):
        d = os.path.join(self.home, ".t3", "userdata")
        os.makedirs(d)
        con = sqlite3.connect(os.path.join(d, "statev2.sqlite"))
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT)")
        con.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
                        [(f"mcp:launch:{k}", json.dumps(v)) for k, v in payloads.items()])
        con.commit()
        con.close()

    def test_subagent_is_told_once_and_nothing_is_decided(self):
        out = self.run_hook(agent="a1")
        self.assertEqual(out, {"hookEventName": "PreToolUse", "additionalContext": sbsuite.LINE})
        self.assertIsNone(self.run_hook(agent="a1"))
        self.assertTrue(self.run_hook(agent="a2"))
        self.assertTrue(self.run_hook(agent="a1", session="s2"))

    def test_only_certain_helpers(self):
        self.assertIsNone(self.run_hook())                                          # the session the user talks to
        self.threads(own={"delegatedFrom": None}, far={"delegatedFrom": {"threadId": "t"}})
        for thread, told in {"0c1d-user": False, "mcp:1234": False, "mcp:launch:own": False, "mcp:launch:gone": False,
                             "mcp:launch:far": True, "thread:delegated-task:x": True}.items():
            self.assertEqual(bool(self.run_hook(T3CODE_THREAD_ID=thread)), told, thread)

    def test_t3s_database_missing_or_locked(self):
        self.assertIsNone(self.run_hook(T3CODE_THREAD_ID="mcp:launch:far"))
        self.threads(far={"delegatedFrom": {"threadId": "t"}})
        con = sqlite3.connect(os.path.join(self.home, ".t3", "userdata", "statev2.sqlite"), isolation_level=None)
        con.execute("BEGIN EXCLUSIVE")
        self.assertIsNone(self.run_hook(T3CODE_THREAD_ID="mcp:launch:far"))
        con.close()

    def test_a_partial_run_leaves_the_one_time_for_later(self):
        self.assertIsNone(self.run_hook("npx vitest run src/a.test.ts", agent="a1"))
        self.assertTrue(self.run_hook(agent="a1"))

    def test_a_refused_command_gets_only_the_refusal(self):
        self.assertEqual(self.run_hook("pkill -f app.js; npm test", agent="a1")["permissionDecision"], "deny")
        self.assertTrue(self.run_hook(agent="a1"))

    def test_switches(self):
        self.assertIsNone(self.run_hook("TREEHOUSE_SUITE_NOTE=off npm test", agent="a1"))
        self.assertIsNone(self.run_hook(agent="a1", TREEHOUSE_SUITE_NOTE="off"))

        def box(*a, cwd=self.repo):
            code = ("import sys, argparse, sbsuite; p = argparse.ArgumentParser(); sbsuite.add_parsers(p.add_subparsers(), sys.argv[1]); "
                    "a = p.parse_args(['suite-note', *sys.argv[2:]]); a.fn(a)")
            return subprocess.run([sys.executable, "-c", code, self.home, *a], cwd=cwd, check=True, capture_output=True, text=True,
                                  env=dict(os.environ, PYTHONPATH=os.path.join(ROOT, "lib"))).stdout
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=a", "-c", "user.email=a@example.net", "commit", "-q", "--allow-empty",
                        "-m", "x"], check=True)
        tree, other = os.path.join(self.home, "tree"), os.path.join(self.home, "other")
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", tree], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", other], check=True)
        self.assertIn(self.repo, box("off", "--project", cwd=tree))      # one project: all its worktrees, no other project
        self.assertIsNone(self.run_hook(agent="a1"))
        self.assertIsNone(self.run_hook(agent="a1", cwd=tree))
        self.assertTrue(self.run_hook(agent="a3", cwd=other))
        box("on", "--project")
        self.assertTrue(self.run_hook(agent="a1"))
        box("off")
        self.assertIsNone(self.run_hook(agent="a4"))
        box("on")
        self.assertTrue(self.run_hook(agent="a4"))

    def test_trouble_is_silence(self):
        with open(os.path.join(self.home, ".sharedbox"), "w"):      # nothing can be remembered: not told, not told each time
            pass
        self.assertIsNone(self.run_hook(agent="a1"))


if __name__ == "__main__":
    unittest.main()
