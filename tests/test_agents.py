"""lib/sbagents.py: one answer to "is this a coding agent?" for every part of treehouse, and "did any agent work on
this project lately?" for every provider. The OOM guard and earlyoom keep their own lists in other languages; these
tests keep them equal to it. Stdlib only, no root.
    python3 -m unittest tests.test_agents -v"""

import hashlib
import os
import re
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbagents as a  # noqa: E402


class Which(unittest.TestCase):
    def test_native_agents_by_name(self):
        for comm, want in (("claude", "claude"), ("codex", "codex"), ("opencode", "opencode"),
                           ("antigravity", "antigravity"), ("agy", "antigravity"), ("gemini", "gemini")):
            self.assertEqual(a.which(comm, []), want, comm)

    def test_node_agents_by_their_script(self):
        self.assertEqual(a.which("MainThread", ["node", "/usr/lib/node_modules/@google/gemini-cli/dist/index.js"]),
                         "gemini")
        self.assertEqual(a.which("node", ["/usr/bin/node", "/opt/sharedbox/agents/openai+codex/current/node_modules/"
                                          "@openai/codex/bin/codex.js"]), "codex")
        self.assertEqual(a.which("x", ["/opt/sharedbox/agents/google+antigravity/current/antigravity"]),
                         "antigravity")
        self.assertEqual(a.which("x", ["/home/alice/.local/bin/claude", "--output-format"]), "claude")

    def test_whole_path_parts_only(self):
        # a Nix store path that happens to contain "agy", dev servers, T3 itself: not agents
        self.assertIsNone(a.which("sh", ["sh", "-e", "/nix/store/afagy7md5ncmm3rn4-vm-run"]))
        self.assertIsNone(a.which("MainThread", ["node", "/home/alice/app/node_modules/.bin/vite"]))
        self.assertIsNone(a.which("t3", ["/home/alice/.t3/runtime/versions/0.1.17/t3", "serve"]))
        self.assertIsNone(a.which("bash", ["bash", "-c", "echo claude"]))
        self.assertIsNone(a.which("python3", ["python3", "/home/alice/claude-notes/run.py"]))

    def test_t3_scopes(self):
        self.assertEqual(a.t3_scope_provider("t3code-claude-0511d4b5.scope"), "claude")
        self.assertEqual(a.t3_scope_provider("t3code-acp-1a2b3c4d.scope"), "acp")
        for unit in ("t3code-terminal-1a2b3c4d.scope", "t3code-preview-1a2b3c4d.scope", "sb-t3.service",
                     "session-4.scope", "t3code.service", "tmux-spawn-1.scope", "t3code-claude.scope"):
            self.assertIsNone(a.t3_scope_provider(unit), unit)


class Sessions(unittest.TestCase):
    def test_a_launcher_its_program_and_its_search_tool_are_one_session(self):
        """Counted as three, a 24-core machine with idle sessions looked full and got no work."""
        import sbcommon as sb
        with tempfile.TemporaryDirectory() as proc:
            for pid, parent, argv0 in ((10, 1, "/bin/sh"), (11, 10, "/opt/x/claude.exe"), (12, 11, "/bin/bash"), (13, 12, "ugrep"),
                                       (14, 12, "claude"), (20, 1, "/opt/y/codex")):
                os.mkdir(f"{proc}/{pid}")
                with open(f"{proc}/{pid}/stat", "w") as f:
                    f.write(f"{pid} (a (b) c) S {parent} 0 0")
                with open(f"{proc}/{pid}/cmdline", "w") as f:
                    f.write(argv0 + "\0--x\0")
            agents = {p: (1000, "claude", 0) for p in (10, 11, 13, 14, 20, 99)}      # 99 has just ended
            self.assertEqual(sb.agent_sessions(proc, agents), 3)      # 10, the one its shell started (14), and 20


class SameListsEverywhere(unittest.TestCase):
    def test_oom_guard_names_every_agent(self):
        with open(os.path.join(ROOT, "bin", "sharedbox-agent-guard")) as f:
            m = re.search(r"^AGENTS='\^\((.*)\)\$'$", f.read(), re.M)
        self.assertIsNotNone(m)
        guard = {x.replace("\\.", ".") for x in m.group(1).split("|")}
        self.assertEqual(guard, set(a.GUARD_COMMS))

    def test_earlyoom_avoids_every_native_agent(self):
        with open(os.path.join(ROOT, "nix", "parts", "memory.nix")) as f:
            avoid = re.search(r'"--avoid" "\^\((.*?)\)\$"', f.read()).group(1)
        rx = re.compile("^(" + avoid + ")$")
        for comm in a.NATIVE_COMMS + a.T3_COMMS:
            self.assertTrue(rx.match(comm), comm)
        for comm in ("node", "node-MainThread", "MainThread"):   # every Node program: must stay killable
            self.assertFalse(rx.match(comm), comm)

    def test_telemetry_and_health_use_it(self):
        import sbtelemetry
        self.assertIs(sbtelemetry.AGENT_COMMS, a.AGENT_COMMS)
        self.assertEqual(sbtelemetry.agent_of("node", ["node", "/x/@google/gemini-cli/dist/index.js"]), "gemini")
        self.assertEqual(sbtelemetry.agent_of("antigravity", []), "antigravity")
        with open(os.path.join(ROOT, "lib", "sharedbox-health")) as f:
            self.assertIn("sbagents.is_agent_comm(comm)", f.read())


class ProjectActivity(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory(prefix="sbagents-"))
        self.now = time.time()

    def test_claude_transcripts(self):
        d = os.path.join(self.home, ".claude", "projects", "-home-alice-shop-api")
        os.makedirs(d)
        open(os.path.join(d, "s.jsonl"), "w").close()
        self.assertGreater(a.last_project_activity(self.home, {"shop-api"}, self.now - 60, self.now), 0)
        self.assertEqual(a.last_project_activity(self.home, {"other"}, self.now - 60, self.now), 0)

    def test_codex_sessions_by_their_working_directory(self):
        d = os.path.join(self.home, ".codex", "sessions", "2026", "12", "21")
        os.makedirs(d)
        path = os.path.join(d, "rollout-1.jsonl")
        cache = {}

        def active(project):
            return a.last_project_activity(self.home, {project}, self.now - 60, self.now,
                                           codex_cache=cache) > 0

        with open(path, "w") as f:
            f.write('{"type":"session_meta","payload":{"cwd":"/home/alice/shop-api","id":"x"}}\n'
                    '{"cwd":"/home/alice/blog"}\n')
        self.assertTrue(active("shop-api"))
        self.assertFalse(active("blog"))
        self.assertEqual(a.codex_write(self.home, {"shop-api"}, self.now - 60, os.getuid() + 1, cache=cache), 0)
        # Another stack is checked later in the same tick. A replaced file
        # can have the original length and modification time.
        original = os.stat(path)
        with open(path + ".new", "w") as f:
            f.write('{"type":"session_meta","payload":{"cwd":"/home/alice/blog-api","id":"x"}}\n'
                    '{"cwd":"/home/alice/blog"}\n')
        os.utime(path + ".new", ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(path + ".new", path)
        self.assertTrue(active("blog-api"))
        self.assertFalse(active("shop-api"))
        old = self.now - 10 * 3600
        os.utime(path, (old, old))
        self.assertFalse(active("blog-api"))

    def test_codex_never_follows_links(self):
        d = os.path.join(self.home, ".codex", "sessions", "2026", "12", "21")
        os.makedirs(d)
        target = os.path.join(self.home, "secret.jsonl")
        with open(target, "w") as f:
            f.write('{"payload":{"cwd":"/home/alice/shop-api"}}\n')
        os.symlink(target, os.path.join(d, "rollout-2.jsonl"))
        self.assertEqual(a.last_project_activity(self.home, {"shop-api"}, self.now - 60, self.now), 0)

    def test_gemini_project_folders(self):
        h = hashlib.sha256(b"/home/alice/shop-api").hexdigest()
        d = os.path.join(self.home, ".gemini", "tmp", h, "chats")
        os.makedirs(d)
        open(os.path.join(d, "c.json"), "w").close()
        self.assertGreater(a.last_project_activity(self.home, {"zzzz"}, self.now - 60, self.now,
                                                   workdirs=["/home/alice/shop-api/"]), 0)

    def test_db_idle_counts_every_agent(self):
        import sbdbidle
        d = os.path.join(self.home, ".codex", "sessions", "2026", "12", "21")
        os.makedirs(d)
        with open(os.path.join(d, "rollout-1.jsonl"), "w") as f:
            f.write('{"payload":{"cwd":"/home/alice/shop-api"}}\n')
        self.assertGreater(sbdbidle.last_agent_write(self.home, {"shop-api"}, self.now - 60), 0)


if __name__ == "__main__":
    unittest.main()
