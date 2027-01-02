"""lib/sharedbox-cmd-guard: refuses the few commands that defeat themselves on a shared machine, takes `timeout` off
checks, lets everything else through. Cases are shapes agents really ran."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "lib", "sharedbox-cmd-guard")
loader = importlib.machinery.SourceFileLoader("cmd_guard", PATH)
guard = importlib.util.module_from_spec(importlib.util.spec_from_loader("cmd_guard", loader))
loader.exec_module(guard)

DENY = [
    'pkill -f "orphans.mjs" 2>/dev/null; node orphans.mjs',
    "cd app && pkill -f server.py; python3 server.py",
    'pkill -9f "vite --port 5173"',
    "pgrep -f 'test/runner' | xargs -r kill",
    'for p in $(pgrep -u ada -f "bench/run.mjs"); do kill $p; done',
    "(nohup ./run.sh >/dev/null 2>&1 &) ; echo ok",
    "cd srv && setsid node index.js &",
    "until grep -q '^done' /tmp/claude-1000/x/tasks/b1.output; do sleep 10; done; cat /tmp/claude-1000/x/tasks/b1.output",
    "while kill -0 4242 2>/dev/null; do sleep 5; done; head -80 /tmp/claude-1000/x/tasks/b7.output",
    "cat > run.sh <<'EOF'\nnode app.js\nEOF\nnohup ./run.sh &",                      # after the body: a command
    "python3 - <<-PY\n\tprint(1)\n\tPY\npkill -f 'node app'",
]
ALLOW = [
    "pkill -f '[s]erver.py'",
    "pkill -P $$ -f 'vercel ls'",
    "pkill node",
    "pgrep -fa 'node --test' | cut -c1-80",
    "kill $(cat app.pid)",
    "timeout 5 curl -s http://127.0.0.1:8080/health",
    "until curl -sf http://127.0.0.1:8080/; do sleep 1; done",
    "grep -rn nohup docs/",
    "echo 'use setsid carefully' > notes.txt",
    "pkill -f server.py  # treehouse: ok",
    "",
    "cat > NOTES.md <<'EOF'\n- hide processes with `nohup`, or `pkill -f` yourself\nEOF\necho ok",
    "git commit -q -F - <<EOF\nguard: refuse nohup and timeout npm test\nEOF",
]
# given -> what runs instead, in the background
CHANGED = {
    "timeout 300 .venv/bin/python -m pytest -q tests/": ".venv/bin/python -m pytest -q tests/",
    "cd web && timeout -k 5 240s npm test 2>&1 | tail -5": "cd web && npm test 2>&1 | tail -5",
    "CI=1 timeout --signal=KILL 60 env A=1 npx vitest run; timeout 9 cargo test": "CI=1 env A=1 npx vitest run; cargo test",
    "ssh box2 'cd app && timeout 300 npm test'": "ssh box2 'cd app && npm test'",
    "cat > n.md <<'EOF'\ntimeout 5 npm test\nEOF\ntimeout 5 npm test": "cat > n.md <<'EOF'\ntimeout 5 npm test\nEOF\nnpm test",
}
SAME = ["timeout 5 curl -s http://127.0.0.1:8080/health", "git commit -m 'guard: (timeout 300 npm test) is refused'",
        "echo \"it's; timeout 5 npm test\"", "timeout 300 npm test  # treehouse: ok"]


class CmdGuard(unittest.TestCase):
    def test_timeout_around_a_check_is_taken_out(self):
        for cmd, new in CHANGED.items():
            self.assertIsNone(guard.decide({"command": cmd}), cmd)
            self.assertEqual(guard.without_timeout(cmd), new)
        for cmd in SAME:
            self.assertEqual(guard.without_timeout(cmd), cmd)

    def test_refused(self):
        for cmd in DENY:
            self.assertTrue(guard.decide({"command": cmd}), cmd)

    def test_allowed(self):
        for cmd in ALLOW:
            self.assertIsNone(guard.decide({"command": cmd}), cmd)

    def test_background_poll_is_fine(self):
        cmd = "until [ -s /tmp/claude-1000/x/tasks/b1.output ]; do sleep 3; done"
        self.assertTrue(guard.decide({"command": cmd}))
        self.assertIsNone(guard.decide({"command": cmd, "run_in_background": True}))

    def test_hook_protocol(self):
        """What Claude Code reads: a deny decision with the reason, or nothing; never a failure on odd input."""
        def run(ev):
            return subprocess.run([PATH], input=ev, capture_output=True, text=True, timeout=10)
        r = run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "pkill -f app.js"}}))
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual((r.returncode, out["hookEventName"], out["permissionDecision"]), (0, "PreToolUse", "deny"))
        self.assertIn("[s]erver.py", out["permissionDecisionReason"])
        r = run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "timeout 60 npm test", "timeout": 60000, "description": "d"}}))
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["updatedInput"], {"command": "npm test", "timeout": 7200000, "description": "d", "run_in_background": True})
        self.assertNotIn("permissionDecision", out)      # a person who is asked before commands run is still asked
        for ev in (json.dumps({"tool_name": "Read", "tool_input": {"command": "pkill -f x"}}), "not json", ""):
            r = run(ev)
            self.assertEqual((r.returncode, r.stdout), (0, ""), ev)


if __name__ == "__main__":
    unittest.main()
