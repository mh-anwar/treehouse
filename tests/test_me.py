"""Tests for lib/sbme.py (~/me/agents.db). Fake Claude Code and Codex transcripts in a temp home; no network, no root:
    python3 -m unittest tests.test_me -v"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbme  # noqa: E402


def claude_lines(sid="s1"):
    t = "2026-11-21T10:00:{:02d}.000Z"
    return [
        {"type": "custom-title", "customTitle": "Fix the gate"},
        {"type": "user", "timestamp": t.format(0), "cwd": "/home/x/proj", "message": {"content": "Please fix the gate"}},
        {"type": "assistant", "timestamp": t.format(5), "message": {"model": "claude-opus-5-5",
         "usage": {"output_tokens": 40, "cache_read_input_tokens": 1000},
         "content": [{"type": "thinking", "thinking": "The gate probably fails on the redirect.", "signature": "x"},
                     {"type": "redacted_thinking", "data": "opaque"},
                     {"type": "text", "text": "Looking at it."},
                     {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "sleep 3; ls"}}]}},
        {"type": "user", "timestamp": t.format(9), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu1", "is_error": True, "content": "Exit code 2\nnope"}]}},
        {"type": "user", "timestamp": t.format(10), "isMeta": True, "message": {"content": "<system>meta</system>"}},
        {"type": "assistant", "timestamp": t.format(20), "message": {"content": [{"type": "text", "text": "Done."}]}},
    ]


def codex_lines():
    t = "2026-11-21T11:00:{:02d}.000Z"
    return [
        {"type": "session_meta", "timestamp": t.format(0), "payload": {"id": "cx1", "cwd": "/home/x/p2"}},
        {"type": "turn_context", "timestamp": t.format(0), "payload": {"model": "gpt-6"}},
        {"type": "response_item", "timestamp": t.format(1), "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "count the beads"}]}},
        {"type": "response_item", "timestamp": t.format(2), "payload": {"type": "function_call", "name": "exec_command",
         "call_id": "c1", "arguments": json.dumps({"cmd": "bd list | wc -l"})}},
        {"type": "response_item", "timestamp": t.format(4), "payload": {"type": "function_call_output", "call_id": "c1",
         "output": "Process exited with code 0\n42"}},
        {"type": "response_item", "timestamp": t.format(6), "payload": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "There are 42 beads."}]}},
    ]


def write(path, lines):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        for x in lines:
            f.write(json.dumps(x) + "\n")
    old = time.time() - 120          # ingest skips files written in the last 20 s
    os.utime(path, (old, old))


class MeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.cl = os.path.join(self.home, ".claude/projects/-home-x-proj/s1.jsonl")
        self.cx = os.path.join(self.home, ".codex/sessions/2026/11/21/rollout-cx1.jsonl")
        write(self.cl, claude_lines())
        write(self.cx, codex_lines())

    def tearDown(self):
        self.tmp.cleanup()

    def test_history_connections_close_on_disconnect_and_bad_queries(self):
        sbme.ingest(self.home, "boxb")
        opened = []
        connect = sbme.connect

        def record(*args, **kwargs):
            opened.append(connect(*args, **kwargs))
            return opened[-1]

        with mock.patch.object(sbme, "connect", side_effect=record):
            rows = sbme.export_since(self.home, 0, "boxb")
            next(rows)
            rows.close()
            self.assertIsNone(opened[-1].lock)
            self.assertEqual(len(list(sbme.export_since(self.home, 0, "boxb"))), 2)
            self.assertIsNone(opened[-1].lock)
            with self.assertRaises(ValueError):
                sbme.export_parts(self.home, 0, "boxb", io.StringIO("{"), io.StringIO())
            self.assertIsNone(opened[-1].lock)
            with sbme._lock(os.path.dirname(sbme.db_path(self.home)), exclusive=True, wait=0):
                pass
            for query, invalid in ((sbme.sql, "DELETE FROM messages"), (sbme.search, '"unterminated')):
                with self.subTest(query=query.__name__):
                    with self.assertRaises(sqlite3.OperationalError):
                        query(self.home, invalid)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        opened[-1].execute("SELECT 1")

    def test_legacy_export_closes_pipe_and_waits_on_bad_data(self):
        modern = mock.Mock(returncode=2, stdout=io.StringIO(), stdin=io.StringIO())
        old = mock.Mock(returncode=0, stdout=io.StringIO())
        with mock.patch.object(sbme.subprocess, "Popen", side_effect=[modern, old]), \
                mock.patch.object(sbme, "import_parts", side_effect=ValueError()), \
                mock.patch.object(sbme, "import_lines", side_effect=ValueError()):
            with self.assertRaises(ValueError):
                sbme._pull_one(None, None, "oak", 0, ())
        self.assertTrue(old.stdout.closed)
        old.wait.assert_called_once()

    def test_parse_claude(self):
        s = sbme.parse(self.cl)
        self.assertEqual(s["title"], "Fix the gate")
        self.assertEqual(s["model"], "claude-opus-5-5")
        self.assertEqual([m["role"] for m in s["messages"]], ["user", "thinking", "assistant", "assistant"])
        self.assertEqual(s["messages"][1]["text"], "The gate probably fails on the redirect.")
        self.assertEqual(s["prompts"], 1)
        self.assertEqual(s["tool_calls"], 1)
        self.assertEqual(s["errors"], 1)
        self.assertEqual(s["tools"][0]["dur_s"], 4.0)
        self.assertEqual(s["wall_s"], 20.0)
        self.assertEqual(s["out_tokens"], 40)

    def test_parse_claude_queued_and_workflow_parent(self):
        """Prompts typed while the agent is busy exist only as queued_command attachments; harness notifications
        queued the same way are not prompts; a later replay of the same text isn't stored twice."""
        t = "2026-11-21T10:01:{:02d}.000Z"
        q = lambda i, prompt, **kw: {"type": "attachment", "timestamp": t.format(i),
                                     "attachment": {"type": "queued_command", "prompt": prompt, **kw}}
        write(self.cl, claude_lines() + [
            q(1, "also check the logs"),
            q(2, [{"type": "image", "source": {}}, {"type": "text", "text": "what is this screenshot"}]),
            q(3, "<task-notification>done</task-notification>", origin={"kind": "task-notification"}),
            {"type": "user", "timestamp": t.format(4), "message": {"content": "also check the logs"}},
            {"type": "user", "timestamp": t.format(5), "message": {"content": "<pasted_content>a log</pasted_content>"}},
        ])
        s = sbme.parse(self.cl)
        users = [m["text"] for m in s["messages"] if m["role"] == "user"]
        self.assertEqual(users, ["Please fix the gate", "also check the logs", "what is this screenshot",
                                 "<pasted_content>a log</pasted_content>"])
        wf = os.path.join(self.home, ".claude/projects/-home-x-proj/s1/subagents/workflows/wf_1/agent-a.jsonl")
        write(wf, claude_lines())
        self.assertEqual(sbme.parse(wf)["parent"], "s1")

    def test_parse_codex(self):
        s = sbme.parse(self.cx)
        self.assertEqual((s["agent"], s["session"], s["model"]), ("codex", "cx1", "gpt-6"))
        self.assertEqual(s["tools"][0]["input"], "bd list | wc -l")
        self.assertEqual(s["errors"], 0)
        self.assertEqual(s["prompts"], 1)

    def test_codex_failures_and_injected_rules(self):
        """Current Codex reports results as JSON chunks ("exit_code":1), and injects its rules file and environment
        as user messages: those failed commands counted as fine and those texts as prompts."""
        t = "2026-11-21T11:00:{:02d}.000Z"
        lines = codex_lines()[:2] + [
            {"type": "response_item", "timestamp": t.format(1), "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /home/x/p2\n\nrules"}]}},
            {"type": "response_item", "timestamp": t.format(1), "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}},
            {"type": "response_item", "timestamp": t.format(1), "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "<pasted_content>a log</pasted_content> why?"}]}},
            {"type": "response_item", "timestamp": t.format(2), "payload": {"type": "function_call",
             "name": "exec_command", "call_id": "c1", "arguments": json.dumps({"cmd": "false"})}},
            {"type": "response_item", "timestamp": t.format(3), "payload": {"type": "function_call_output",
             "call_id": "c1", "output": json.dumps({"chunk_id": "a", "exit_code": 1, "output": ""})}},
            {"type": "response_item", "timestamp": t.format(2), "payload": {"type": "function_call",
             "name": "exec_command", "call_id": "c2", "arguments": json.dumps({"cmd": "cat log"})}},
            {"type": "response_item", "timestamp": t.format(3), "payload": {"type": "function_call_output",
             "call_id": "c2", "output": json.dumps({"exit_code": 0, "output": "Error: old line in a log"})}}]
        p = os.path.join(self.home, ".codex/sessions/2026/11/21/rollout-x.jsonl")
        write(p, lines)
        s = sbme.parse(p)
        self.assertEqual([m["text"][:16] for m in s["messages"] if m["role"] == "user"], ["<pasted_content>"])
        self.assertEqual([tc["is_error"] for tc in s["tools"]], [1, 0])

    def test_shipped_guides_are_known(self):
        """A guide still equal to a shipped text is refreshed: the current texts must be in OLD_GUIDES, or the next
        edit reaches nobody."""
        self.assertIn(sbme._sha(sbme.AGENTS_MD.encode()), sbme.OLD_GUIDES)
        self.assertIn(sbme._sha(sbme.QUERIES_MD.encode()), sbme.OLD_GUIDES)

    def test_ingest_incremental_search_sql(self):
        r = sbme.ingest(self.home, "boxa")
        self.assertEqual((r["parsed"], r["errors"]), (2, 0))
        self.assertEqual(oct(os.stat(sbme.me_dir(self.home)).st_mode & 0o777), "0o700")
        self.assertEqual(oct(os.stat(sbme.db_path(self.home)).st_mode & 0o777), "0o600")
        self.assertTrue(os.path.exists(os.path.join(self.home, "me", "AGENTS.md")))
        self.assertEqual(sbme.ingest(self.home, "boxa")["parsed"], 0)      # unchanged: skipped
        rows = sbme.search(self.home, "gate")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "boxa")
        # the file grows: parsed again, old rows replaced (no duplicates in the index)
        write(self.cl, claude_lines() + [{"type": "user", "timestamp": "2026-11-21T10:01:00.000Z",
                                          "message": {"content": "and the gate tests"}}])
        self.assertEqual(sbme.ingest(self.home, "boxa")["parsed"], 1)
        self.assertEqual(len(sbme.search(self.home, "gate")), 2)
        cols, rows = sbme.sql(self.home, "SELECT count(*) FROM messages WHERE sid='boxa:claude:s1'")
        self.assertEqual(rows[0][0], 5)

    def test_export_import_between_boxes(self):
        sbme.ingest(self.home, "boxb")
        lines = list(sbme.export_since(self.home, 0, "boxb"))
        self.assertEqual(len(lines), 2)
        with tempfile.TemporaryDirectory() as other:
            sbme.ensure_dir(other)
            con = sbme.connect(sbme.db_path(other))
            self.assertEqual(sbme.import_lines(con, lines, sbme.hider(other)), 2)
            self.assertEqual(sbme.import_lines(con, lines, sbme.hider(other)), 2)          # idempotent
            con.close()
            st = sbme.stats(other)
            self.assertEqual((st["sessions"], st["messages"]), (2, 5))
            self.assertEqual(len(sbme.search(other, "beads")), 2)

    def test_a_growing_session_sends_only_its_new_part(self):
        path = os.path.join(self.home, ".claude/projects/p/long.jsonl")
        t = "2026-11-21T10:{:02d}:{:02d}.000Z"
        talk = [{"type": "user", "timestamp": t.format(i // 60, i % 60), "message": {"content": f"line {i} " + "x" * 500}}
                for i in range(400)]
        write(path, talk[:300])
        sbme.ingest(self.home, "boxb")
        size = {}

        def sync(con):
            """One pull over two pipes, as over ssh."""
            r1, w1 = os.pipe()
            r2, w2 = os.pipe()
            sent = []

            def send():
                class Out:
                    def __init__(self, f):
                        self.f = f

                    def write(self, x):
                        sent.append(len(x))
                        self.f.write(x)

                    def flush(self):
                        self.f.flush()
                with os.fdopen(r2) as inp, os.fdopen(w1, "w") as out:
                    sbme.export_parts(self.home, 0, "boxb", inp, Out(out))
            th = threading.Thread(target=send)
            th.start()
            with os.fdopen(r1) as src, os.fdopen(w2, "w") as reply:
                n = sbme.import_parts(con, src, reply, sbme.hider(other))
            th.join()
            size["sent"] = sum(sent)
            return n

        def rows(home):
            return [sbme.sql(home, q)[1] for q in (
                "SELECT sid,seq,ts,role,text FROM messages ORDER BY sid,seq",
                "SELECT sid,seq,name,input,output,is_error FROM tool_calls ORDER BY sid,seq",
                "SELECT sid,seq,in_len,out_len FROM tool_blobs ORDER BY sid,seq",
                "SELECT id,prompts,tool_calls FROM sessions ORDER BY id")]
        with tempfile.TemporaryDirectory() as other:
            sbme.ensure_dir(other)
            con = sbme.connect(sbme.db_path(other))
            sync(con)
            self.assertEqual(rows(other), rows(self.home))
            first = size["sent"]
            write(path, talk)
            sbme.ingest(self.home, "boxb")
            sync(con)
            self.assertEqual(rows(other), rows(self.home))
            self.assertLess(size["sent"], first / 2)
            sync(con)
            self.assertLess(size["sent"], 5000)          # nothing changed: only the lists
            write(path, talk[:10])                       # a rewritten, shorter transcript: the rest goes
            sbme.ingest(self.home, "boxb")
            sync(con)
            self.assertEqual(rows(other), rows(self.home))
            with self.assertRaises(ValueError):          # the sender died
                sbme.import_parts(con, io.StringIO(""), io.StringIO(), sbme.hider(other))
            con.close()

    def test_pull_from_an_older_treehouse_and_a_dead_machine(self):
        """A fake ssh runs this code's exporter; `old` refuses --parts as an older version's argparse does."""
        sbme.ingest(self.home, "boxb")
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "ssh"), "w") as f:
            f.write(f"""#!{sys.executable}
import sys
sys.path.insert(0, {os.path.dirname(sbme.__file__)!r})
import sbme
dest, cmd = sys.argv[-2:]
parts = "--parts" in cmd
if dest == "dead": sys.exit(255)
if dest == "old" and parts: sys.exit(2)
if parts: sbme.export_parts({self.home!r}, 0, "boxb", sys.stdin, sys.stdout)
else: print(*sbme.export_since({self.home!r}, 0, "boxb"), sep="\\n")
""")
        os.chmod(os.path.join(bindir, "ssh"), 0o755)
        with mock.patch.dict(os.environ, PATH=bindir + ":" + os.environ["PATH"]):
            for dest in ("new", "old"):
                with tempfile.TemporaryDirectory() as other:
                    sbme.ensure_dir(other)
                    self.assertEqual(sbme.pull(other, {"boxb": dest}), {"boxb": 2})
                    self.assertEqual(sbme.stats(other)["messages"], 5)
            with tempfile.TemporaryDirectory() as other:
                sbme.ensure_dir(other)
                self.assertEqual(sbme.pull(other, {"boxb": "dead"}), {"boxb": "error (exit 255)"})

    def test_a_machine_never_reached_is_asked_rarely(self):
        sbme.ensure_dir(self.home)
        both = {"birchbox": "ada@100.64.0.1", "oakbox": "ada@100.64.0.2"}
        self.assertEqual(sbme.worth_asking(self.home, both), both)       # nothing tried yet
        with mock.patch.object(sbme, "_pull_one", lambda con, h, dest, since, opts: 0):
            sbme.pull(self.home, {"birchbox": both["birchbox"]})
        with mock.patch.object(sbme, "_pull_one", side_effect=ValueError("exit 255")):
            sbme.pull(self.home, both)
        self.assertEqual(list(sbme.worth_asking(self.home, both)), ["birchbox"])     # it answered before: asked every time
        with mock.patch.object(sbme.time, "time", return_value=sbme.time.time() + 7 * 3600):
            self.assertEqual(sbme.worth_asking(self.home, both), both)

    def test_keep_history(self):
        p = os.path.join(self.home, ".claude/settings.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"model": "opus", "cleanupPeriodDays": 30}, f)
        self.assertEqual(sbme.keep_history(self.home), [".claude/settings.json", ".codex/config.toml"])
        with open(p) as f:
            d = json.load(f)
        self.assertEqual(d, {"model": "opus", "cleanupPeriodDays": sbme.KEEP_DAYS})
        self.assertEqual(sbme.keep_history(self.home), [])               # already forever
        with open(p, "w") as f:
            f.write("{not json")
        self.assertEqual(sbme.keep_history(self.home), [])               # never rewrites what it can't parse

    def test_due(self):
        self.assertTrue(sbme.due(self.home))
        sbme.ingest(self.home, "boxa")
        sbtestenv.load_box()
        import sbboxprojects as projects
        with (mock.patch.object(projects, "HOME", self.home),
              mock.patch.object(projects.sb, "read_psi", return_value={"full": 25}),
              mock.patch.object(projects, "telemetry_tick") as telemetry,
              mock.patch.object(sbme, "keep_history", side_effect=AssertionError("started history pass")),
              mock.patch.object(sys, "stdin", io.StringIO("{}")),
              mock.patch.object(sys, "stdout", io.StringIO()) as out):
            projects.cmd_me_tick(None)
            self.assertFalse(json.loads(out.getvalue())["ran"])
            telemetry.assert_called_once()
        # A deferred pass must still be due once the disk recovers.
        self.assertTrue(sbme.due(self.home))
        self.assertFalse(sbme.due(self.home))


LONG = "".join(f"line {i}: {'x' * 60}\n" for i in range(5000))        # ~340 KB: over the 256 KB cap


def claude_lines_v2():
    t = "2026-11-22T09:00:{:02d}.000Z"
    big = "def f():\n" + "    return 1\n" * 400
    return [
        {"type": "user", "timestamp": t.format(0), "cwd": "/home/x/q", "message": {"content": "write the module"}},
        {"type": "assistant", "timestamp": t.format(2), "message": {"model": "claude-opus-5-5", "content": [
            {"type": "thinking", "thinking": "Plan: write mod.py then run the zebra tests."},
            {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "/home/x/q/mod.py", "content": big}},
            {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "ls", "description": "List"}},
            {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "cat big.log"}}]}},
        {"type": "user", "timestamp": t.format(3), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "w1", "content": "File created"},
            {"type": "tool_result", "tool_use_id": "b1", "content": "a\nb"},
            {"type": "tool_result", "tool_use_id": "b2", "content": [{"type": "text", "text": LONG}]}]}},
    ]


def codex_reasoning_lines():
    t = "2026-11-22T12:00:{:02d}.000Z"
    return [
        {"type": "session_meta", "timestamp": t.format(0), "payload": {"id": "cx2", "cwd": "/home/x/p3"}},
        {"type": "response_item", "timestamp": t.format(1), "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "deploy it"}]}},
        {"type": "response_item", "timestamp": t.format(2), "payload": {"type": "reasoning", "encrypted_content": "gAAA",
         "summary": [{"type": "summary_text", "text": "**Checking the walrus config**"},
                     {"type": "summary_text", "text": "Then deploy."}], "content": None}},
        {"type": "event_msg", "timestamp": t.format(2), "payload": {"type": "item_completed", "item": {
            "type": "Reasoning", "summary_text": ["**Checking the walrus config**"], "raw_content": []}}},
        {"type": "response_item", "timestamp": t.format(3), "payload": {"type": "reasoning", "encrypted_content": "gAAA",
         "summary": [], "content": None}},
        {"type": "response_item", "timestamp": t.format(4), "payload": {"type": "custom_tool_call", "name": "exec",
         "call_id": "e1", "input": "x" * 3000}},
        {"type": "response_item", "timestamp": t.format(5), "payload": {"type": "custom_tool_call_output",
         "call_id": "e1", "output": LONG[:4000]}},
        {"type": "response_item", "timestamp": t.format(6), "payload": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "Deployed."}]}},
    ]


OLD_SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE files(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, session TEXT, box TEXT);
CREATE TABLE sessions(id TEXT PRIMARY KEY, box TEXT, agent TEXT, session TEXT, parent TEXT, path TEXT, cwd TEXT,
  title TEXT, model TEXT, started REAL, ended REAL, wall_s REAL, active_s REAL, idle_gaps INTEGER, prompts INTEGER,
  tool_calls INTEGER, tool_s REAL, errors INTEGER, interrupts INTEGER, compactions INTEGER, out_tokens INTEGER,
  cache_read_tokens INTEGER, updated REAL);
CREATE TABLE messages(id INTEGER PRIMARY KEY, sid TEXT NOT NULL, seq INTEGER, ts REAL, role TEXT, text TEXT);
CREATE TABLE tool_calls(id INTEGER PRIMARY KEY, sid TEXT NOT NULL, seq INTEGER, ts REAL, name TEXT, input TEXT,
  output TEXT, dur_s REAL, is_error INTEGER);
CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
INSERT INTO meta VALUES('schema', '1');
"""


class FullHistoryTest(unittest.TestCase):
    """Thinking, reasoning summaries, full tool output, raw archive, migration, Codex config, T3 threads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.cl = os.path.join(self.home, ".claude/projects/-home-x-q/s2.jsonl")
        self.sub = os.path.join(self.home, ".claude/projects/-home-x-q/s2/subagents/agent-a1.jsonl")
        self.cx = os.path.join(self.home, ".codex/sessions/2026/11/22/rollout-cx2.jsonl")
        write(self.cl, claude_lines_v2())
        write(self.sub, claude_lines())
        write(self.cx, codex_reasoning_lines())

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_tool_io(self):
        s = sbme.parse(self.cl)
        w, ls, cat = s["tools"]
        self.assertEqual(w["input"], "/home/x/q/mod.py")
        self.assertIn("return 1", json.loads(w["full_in"])["content"])
        self.assertIn('"description"', ls["full_in"])         # every field kept, even a short description
        self.assertIsNone(ls["full_out"])
        self.assertEqual(len(cat["output"]), sbme.TOOL_OUT_MAX + 1)
        self.assertEqual(cat["out_len"], len(LONG))
        self.assertEqual(cat["full_out"], LONG[:sbme.TOOL_FULL_MAX])
        sbme.ingest(self.home, "boxa")
        cols, rows = sbme.sql(self.home, "SELECT t.name, b.out_len, unz(b.output_z), unz(b.input_z) FROM tool_calls t "
                                         "JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq "
                                         "WHERE t.sid='boxa:claude:s2' ORDER BY t.seq")
        self.assertEqual([r[0] for r in rows], ["Write", "Bash", "Bash"])   # ls: its description; cat: output
        self.assertEqual(rows[2][1], len(LONG))
        self.assertEqual(rows[2][2], LONG[:sbme.TOOL_FULL_MAX])
        self.assertIsNone(rows[2][3])                         # cat: its command was the whole input
        self.assertLess(os.path.getsize(sbme.db_path(self.home)), 400_000)   # compressed, not 340 KB+ raw

    def test_codex_reasoning(self):
        s = sbme.parse(self.cx)
        self.assertEqual([m["role"] for m in s["messages"]], ["user", "thinking", "assistant"])
        self.assertEqual(s["messages"][1]["text"], "**Checking the walrus config**\n\nThen deploy.")
        self.assertEqual(s["tools"][0]["full_in"], "x" * 3000)
        # older Codex: reasoning only as event_msgs -> used, in order
        lines = [x for x in codex_reasoning_lines() if x["payload"].get("type") != "reasoning"]
        lines.insert(2, {"type": "event_msg", "timestamp": "2026-11-22T12:00:02.000Z",
                         "payload": {"type": "agent_reasoning", "text": "Old style thought"}})
        write(self.cx, lines)
        s = sbme.parse(self.cx)
        self.assertEqual([m["role"] for m in s["messages"]], ["user", "thinking", "thinking", "assistant"])
        self.assertEqual(s["messages"][1]["text"], "Old style thought")

    def test_codex_subagent_keeps_its_own_id(self):
        # A Codex helper agent's file starts with its own session_meta, then a copy of its parent's history
        # (parent's session_meta included). It must stay its own session, linked to the parent.
        spawn = {"subagent": {"thread_spawn": {"parent_thread_id": "cx1", "depth": 1}}}
        lines = [{"type": "session_meta", "timestamp": "2026-11-21T11:01:00.000Z",
                  "payload": {"id": "cxsub", "cwd": "/home/x/p2", "source": spawn}}] + codex_lines()
        sub = os.path.join(os.path.dirname(self.cx), "rollout-cxsub.jsonl")
        write(sub, lines)
        s = sbme.parse(sub)
        self.assertEqual((s["session"], s.get("parent")), ("cxsub", "cx1"))
        self.assertEqual(sbme.parse(self.cx).get("parent"), None)
        sbme.ingest(self.home, "boxa")
        cols, rows = sbme.sql(self.home, "SELECT parent, prompts FROM sessions WHERE id='boxa:codex:cxsub'")
        self.assertEqual([tuple(r) for r in rows], [("cx1", 1)])
        cols, rows = sbme.sql(self.home, "SELECT count(*) FROM sessions WHERE agent='codex'")
        self.assertEqual(rows[0][0], 2)                     # parent kept as its own row, not overwritten

    def test_search_leaves_thinking_out_unless_asked(self):
        sbme.ingest(self.home, "boxa")
        self.assertEqual(sbme.search(self.home, "zebra"), [])
        rows = sbme.search(self.home, "zebra", thinking=True)
        self.assertEqual([r[3] for r in rows], ["thinking"])
        self.assertEqual(len(sbme.search(self.home, "walrus", thinking=True)), 1)
        st = sbme.stats(self.home)
        self.assertEqual(st["thinking"], 3)                 # claude s2, its subagent, codex
        self.assertEqual(st["full_tool_io"], 4)             # Write input, ls description, cat output, exec input+output

    def raw(self, deadline=None):
        con = sbme.connect(sbme.db_path(self.home))
        try:
            return sbme.archive_raw(self.home, sbme.hider(self.home), con, deadline)
        finally:
            con.close()

    def test_raw_archive(self):
        import lzma
        r = sbme.ingest(self.home, "boxa")["raw"]
        self.assertEqual((r["files"], r["copied"]), (3, 3))
        dst = os.path.join(self.home, "me/raw/claude/projects/-home-x-q/s2.jsonl.xz")
        with lzma.open(dst, "rb") as f, open(self.cl, "rb") as g:
            self.assertEqual(f.read(), g.read())
        self.assertEqual(oct(os.stat(dst).st_mode & 0o777), "0o600")
        self.assertTrue(os.path.exists(os.path.join(self.home, "me/raw/codex/sessions/2026/11/22/rollout-cx2.jsonl.xz")))
        self.assertTrue(os.path.exists(os.path.join(self.home,
                                                    "me/raw/claude/projects/-home-x-q/s2/subagents/agent-a1.jsonl.xz")))
        self.assertEqual(self.raw()["copied"], 0)          # unchanged: nothing copied
        write(self.cl, claude_lines_v2() + [{"type": "user", "timestamp": "2026-11-22T09:01:00.000Z",
                                             "message": {"content": "more"}}])
        self.assertEqual(self.raw()["copied"], 1)
        with lzma.open(dst, "rb") as f:
            self.assertIn(b'"more"', f.read())
        os.remove(self.cl)                                                  # the agent deletes its transcript
        sbme.ingest(self.home, "boxa")
        self.assertTrue(os.path.exists(dst))                                # the archive keeps it
        self.assertEqual(len(sbme.search(self.home, "module")), 1)          # and so does the index
        # tool-results files are archived too; a budget already spent copies nothing
        tr = os.path.join(self.home, ".claude/projects/-home-x-q/s2/tool-results/t1.txt")
        os.makedirs(os.path.dirname(tr))
        with open(tr, "w") as f:
            f.write("saved output")
        os.utime(tr, (time.time() - 120,) * 2)
        self.assertTrue(self.raw(deadline=time.time() - 1).get("partial"))
        self.assertEqual(self.raw()["copied"], 1)

    def test_budget_stops_and_resumes(self):
        r = sbme.ingest(self.home, "boxa", budget=1e-9)                    # out of time at once
        self.assertEqual((r["parsed"], r.get("partial"), r["raw"].get("partial")), (0, True, True))
        r = sbme.ingest(self.home, "boxa")                                  # the next pass does the rest
        self.assertEqual((r["parsed"], r["raw"]["copied"]), (3, 3))

    def test_migration_from_old_schema(self):
        sbme.ensure_dir(self.home)
        con = sqlite3.connect(sbme.db_path(self.home))
        con.executescript(OLD_SCHEMA)
        st = os.stat(self.cl)
        sid = "boxa:claude:s2"
        con.execute("INSERT INTO files VALUES(?,?,?,?,?)", (self.cl, st.st_size, st.st_mtime, sid, "boxa"))
        con.execute("INSERT INTO sessions(id, box, agent, session, updated) VALUES(?,?,?,?,?)",
                    (sid, "boxa", "claude", "s2", 1.0))
        con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,1,1,'user','write the module')", (sid,))
        con.commit()
        con.close()
        self.assertEqual(sbme.stats(self.home)["full_tool_io"], 0)          # readonly on an old db still works
        r = sbme.ingest(self.home, "boxa")
        self.assertEqual((r["parsed"], r["skipped"], r["errors"]), (3, 0, 0))   # old file parsed again
        cols, rows = sbme.sql(self.home, "SELECT k, v FROM meta WHERE k IN ('schema', 'parser') ORDER BY k")
        self.assertEqual(rows, [("parser", str(sbme.PARSER_VERSION)), ("schema", str(sbme.SCHEMA_VERSION))])
        cols, rows = sbme.sql(self.home, f"SELECT role FROM messages WHERE sid='{sid}' ORDER BY seq")
        self.assertEqual([r[0] for r in rows], ["user", "thinking"])
        self.assertEqual(len(sbme.search(self.home, "module")), 1)          # old rows replaced, FTS clean
        self.assertEqual(sbme.ingest(self.home, "boxa")["parsed"], 0)       # once only
        con = sbme.connect(sbme.db_path(self.home))                         # reconnecting migrates nothing again
        self.assertEqual(con.execute("SELECT count(*) FROM files WHERE size=-1").fetchone()[0], 0)
        con.close()

    def test_export_import_carries_thinking_and_blobs(self):
        sbme.ingest(self.home, "boxb")
        lines = list(sbme.export_since(self.home, 0, "boxb"))
        with tempfile.TemporaryDirectory() as other:
            sbme.ensure_dir(other)
            con = sbme.connect(sbme.db_path(other))
            self.assertEqual(sbme.import_lines(con, lines, sbme.hider(other)), 3)
            self.assertEqual(sbme.import_lines(con, lines, sbme.hider(other)), 3)
            old = []                                                        # what an older box sends: no blobs
            for x in lines:
                d = json.loads(x)
                for t in d["tools"]:
                    t.pop("input_z", None), t.pop("output_z", None)
                old.append(json.dumps(d))
            con.close()
            st = sbme.stats(other)
            self.assertEqual((st["thinking"], st["full_tool_io"]), (3, 4))
            cols, rows = sbme.sql(other, "SELECT unz(output_z) FROM tool_blobs WHERE sid='boxb:claude:s2' "
                                          "AND output_z IS NOT NULL")
            self.assertEqual(rows[0][0], LONG[:sbme.TOOL_FULL_MAX])
            con = sbme.connect(sbme.db_path(other))
            self.assertEqual(sbme.import_lines(con, old, sbme.hider(other)), 3)
            con.close()
            self.assertEqual(sbme.stats(other)["full_tool_io"], 0)

    def test_codex_config(self):
        import tomllib
        cfg = os.path.join(self.home, ".codex/config.toml")
        user = '# mine\nmodel = "gpt-6"\n\n[projects."/home/x"]\ntrust_level = "trusted"\n'
        with open(cfg, "w") as f:
            f.write(user)
        os.chmod(cfg, 0o640)
        self.assertTrue(sbme.keep_codex_reasoning(self.home))
        with open(cfg) as f:
            text = f.read()
        self.assertTrue(text.endswith(user))                                # the user's file kept byte for byte
        d = tomllib.loads(text)
        self.assertEqual(d["model_reasoning_summary"], "detailed")
        self.assertEqual(d["projects"]["/home/x"], {"trust_level": "trusted"})   # not inside the table
        self.assertEqual(oct(os.stat(cfg).st_mode & 0o777), "0o640")
        self.assertFalse(sbme.keep_codex_reasoning(self.home))              # idempotent
        with open(cfg) as f:
            self.assertEqual(f.read(), text)
        for mine in ('model_reasoning_summary = "none"\n', "{broken toml\n"):
            with open(cfg, "w") as f:
                f.write(mine)
            self.assertFalse(sbme.keep_codex_reasoning(self.home))          # never clobbers or rewrites junk
            with open(cfg) as f:
                self.assertEqual(f.read(), mine)
        os.remove(cfg)                                                      # used Codex, no config yet
        self.assertTrue(sbme.keep_codex_reasoning(self.home))
        with open(cfg, "rb") as f:
            self.assertEqual(tomllib.load(f), {"model_reasoning_summary": "detailed"})
        with tempfile.TemporaryDirectory() as fresh:                        # never used Codex: left alone
            self.assertFalse(sbme.keep_codex_reasoning(fresh))
            self.assertFalse(os.path.exists(os.path.join(fresh, ".codex")))

    def test_guides_refresh_only_when_unedited(self):
        d = sbme.me_dir(self.home)
        os.makedirs(d)
        v1 = sbme.AGENTS_MD.replace("thinking", "")                        # not a shipped text: kept
        with open(os.path.join(d, "AGENTS.md"), "w") as f:
            f.write(v1)
        sbme.ensure_dir(self.home)
        with open(os.path.join(d, "AGENTS.md")) as f:
            self.assertEqual(f.read(), v1)
        sbme.OLD_GUIDES.add(sbme._sha(v1.encode()))                        # now it is one we shipped
        try:
            sbme.ensure_dir(self.home)
        finally:
            sbme.OLD_GUIDES.discard(sbme._sha(v1.encode()))
        with open(os.path.join(d, "AGENTS.md")) as f:
            self.assertEqual(f.read(), sbme.AGENTS_MD)
        with open(os.path.join(d, "queries.md")) as f:
            self.assertIn("unz(b.output_z)", f.read())

    def test_t3_threads(self):
        ud = os.path.join(self.home, ".t3/userdata")
        os.makedirs(ud)
        with open(os.path.join(ud, "environment-id"), "w") as f:
            f.write("env1\n")
        t3 = sqlite3.connect(os.path.join(ud, "statev2.sqlite"))
        t3.executescript("""
            CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
              default_provider TEXT, created_at TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id TEXT PRIMARY KEY,
              thread_id TEXT, provider TEXT, updated_at TEXT, payload_json TEXT);
            CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT);
            CREATE TABLE orchestration_v2_projection_messages(message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT,
              created_at TEXT, payload_json TEXT);
            INSERT INTO projection_projects VALUES('p1', 'Q', '/home/x/q');
            INSERT INTO orchestration_v2_projection_threads VALUES
              ('th1', 'p1', 'Write the module', 'claudeAgent', '2026-11-22T09:00:00Z', '2026-11-22T09:05:00Z',
               NULL, NULL, '{}'),
              ('th2', 'p1', 'Review screenshots', 'opencode', '2026-11-22T10:00:00Z', '2026-11-22T10:05:00Z',
               NULL, NULL, '{"worktreePath": "/home/x/q-wt"}');
            INSERT INTO orchestration_v2_projection_provider_threads VALUES
              ('pt1', 'th1', 'claudeAgent', '2026-11-22T09:05:00Z', '{"nativeThreadRef": {"nativeId": "s2"}}'),
              ('pt2', 'th2', 'opencode', '2026-11-22T10:05:00Z', '{"nativeThreadRef": {"nativeId": "ses_9"}}');
            INSERT INTO orchestration_v2_projection_messages VALUES
              ('m1', 'th2', 'user', '2026-11-22T10:00:01Z', '{"text": "look at the octopus screenshot"}'),
              ('m2', 'th2', 'assistant', '2026-11-22T10:00:09Z', '{"text": "It looks fine."}'),
              ('m3', 'th2', 'system', '2026-11-22T10:00:10Z', '{"text": "ignored"}');
        """)
        t3.commit()
        r = sbme.ingest(self.home, "boxa")["t3"]
        self.assertEqual(r, {"threads": 2, "sessions": 1})
        cols, rows = sbme.sql(self.home, "SELECT t.title, t.link, s.id FROM t3_threads t "
                                         "JOIN sessions s ON s.session=t.native_id WHERE t.provider='claudeAgent'")
        self.assertEqual(rows, [("Write the module", "t3-thread://v2/env1/th1", "boxa:claude:s2")])
        rows = sbme.search(self.home, "octopus")
        self.assertEqual([(x[2], x[4]) for x in rows], [("opencode", "Review screenshots")])
        cols, rows = sbme.sql(self.home, "SELECT cwd, prompts, wall_s FROM sessions WHERE id='boxa:opencode:th2'")
        self.assertEqual(rows, [("/home/x/q-wt", 1, 9.0)])
        self.assertEqual(sbme.ingest(self.home, "boxa")["t3"], {"threads": 0, "sessions": 0})   # incremental
        t3.execute("UPDATE orchestration_v2_projection_threads SET title='Renamed', updated_at='2026-11-22T11:00:00Z' "
                   "WHERE thread_id='th1'")
        t3.commit()
        t3.close()
        self.assertEqual(sbme.ingest(self.home, "boxa")["t3"], {"threads": 1, "sessions": 0})
        cols, rows = sbme.sql(self.home, "SELECT title FROM t3_threads WHERE thread_id='th1'")
        self.assertEqual(rows, [("Renamed",)])
        with open(os.path.join(ud, "statev2.sqlite"), "w") as f:            # a T3 we don't understand: skipped
            f.write("not sqlite")
        self.assertEqual(sbme.ingest(self.home, "boxa")["errors"], 0)


    def test_t3_turn_items(self):
        """Providers without a transcript here: the whole thread from T3's turn items, in order, with reasoning,
        commands and output, tool calls, edits and searches; a T3 ingested before turn items is read again once."""
        ud = os.path.join(self.home, ".t3/userdata")
        os.makedirs(ud)
        t3 = sqlite3.connect(os.path.join(ud, "statev2.sqlite"))
        t3.executescript("""
            CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
              default_provider TEXT, created_at TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id TEXT PRIMARY KEY,
              thread_id TEXT, provider TEXT, updated_at TEXT, payload_json TEXT);
            CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT);
            CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id TEXT PRIMARY KEY, thread_id TEXT,
              ordinal INTEGER, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT);
            INSERT INTO orchestration_v2_projection_threads VALUES
              ('th3', NULL, 'Fix the build', 'antigravity', '2026-11-22T10:00:00Z', '2026-11-22T10:05:00Z',
               NULL, NULL, '{}');
        """)
        items = [
            ("user_message", {"text": "fix the walrus build", "startedAt": "2026-11-22T10:00:00Z"}),
            ("reasoning", {"text": "The lockfile is stale.", "startedAt": "2026-11-22T10:00:01Z"}),
            ("command_execution", {"input": "npm ci", "output": "ERR lockfile", "exitCode": 1, "status": "completed",
                                   "startedAt": "2026-11-22T10:00:02Z", "completedAt": "2026-11-22T10:00:05Z"}),
            ("file_change", {"fileName": "/w/package.json", "oldStr": "1.0", "newStr": "1.1", "status": "completed",
                             "startedAt": "2026-11-22T10:00:06Z"}),
            ("dynamic_tool", {"toolName": "read_file", "input": {"path": "/w/a.ts"}, "output": "export {}",
                              "status": "completed", "startedAt": "2026-11-22T10:00:07Z"}),
            ("file_search", {"pattern": "*.ts", "results": [{"fileName": "/w", "preview": "/w/a.ts"}],
                             "startedAt": "2026-11-22T10:00:08Z"}),
            ("checkpoint", {"startedAt": "2026-11-22T10:00:09Z"}),
            ("assistant_message", {"text": "Fixed the lockfile.", "startedAt": "2026-11-22T10:00:10Z"}),
        ]
        t3.executemany("INSERT INTO orchestration_v2_projection_turn_items VALUES(?, 'th3', ?, ?, 'completed', '', ?)",
                       [(f"i{n}", n, ty, json.dumps(p)) for n, (ty, p) in enumerate(items)])
        t3.commit()
        t3.close()
        sbme.ingest(self.home, "boxa")
        sid = "boxa:antigravity:th3"
        cols, rows = sbme.sql(self.home, f"SELECT seq, role, text FROM messages WHERE sid='{sid}' ORDER BY seq")
        self.assertEqual(rows, [(1, "user", "fix the walrus build"), (2, "thinking", "The lockfile is stale."),
                                (7, "assistant", "Fixed the lockfile.")])
        cols, rows = sbme.sql(self.home, f"SELECT seq, name, input, output, is_error, dur_s FROM tool_calls "
                                         f"WHERE sid='{sid}' ORDER BY seq")
        self.assertEqual([r[:5] for r in rows], [(3, "command", "npm ci", "ERR lockfile", 1),
                                                 (4, "file_change", "/w/package.json", "", 0),
                                                 (5, "read_file", '{"path": "/w/a.ts"}', "export {}", 0),
                                                 (6, "file_search", "*.ts", "/w/a.ts", 0)])
        self.assertEqual(rows[0][5], 3.0)
        cols, rows = sbme.sql(self.home, f"SELECT unz(b.input_z) FROM tool_blobs b WHERE sid='{sid}' AND seq=4")
        self.assertEqual(json.loads(rows[0][0])["newStr"], "1.1")                   # the edit itself is kept
        con = sbme.connect(sbme.db_path(self.home))                                 # an older db: T3 read again
        con.execute("UPDATE meta SET v='0' WHERE k='t3_items'")
        con.commit()
        sbme.migrate(con)
        con.close()
        self.assertEqual(sbme.ingest(self.home, "boxa")["t3"], {"threads": 1, "sessions": 1})


class SecondHomeTest(unittest.TestCase):
    """ME_MORE_HOMES: a T3 that moved here from another machine ("old") and kept its home folder."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home, self.hub = (os.path.join(os.path.realpath(t.name), n) for n in ("me-home", "hub"))
        write(os.path.join(self.home, ".claude/projects/-p/s1.jsonl"), claude_lines())
        self.moved = os.path.join(self.hub, ".claude/projects/-p/s2.jsonl")
        write(self.moved, claude_lines("s2"))

    def ids(self):
        return [r[0] for r in sbme.sql(self.home, "SELECT id FROM sessions ORDER BY id")[1]]

    def test_off_unless_set_and_only_own_folders(self):
        sbme.ingest(self.home, "here", more=sbme.more_homes(self.home, ""))
        self.assertEqual(self.ids(), ["here:claude:s1"])
        os.symlink(self.hub, self.hub + "-link")
        os.mkdir(os.path.join(self.home, "inside"))
        bad = f"{self.hub}-link {self.home} {self.home}/inside {os.path.dirname(self.home)} hub /nowhere /etc"
        self.assertEqual(sbme.more_homes(self.home, bad) if os.getuid() else [], [])
        self.assertEqual(sbme.more_homes(self.home, f"{self.hub} {self.hub}/"), [self.hub])

    def test_a_secret_only_the_second_home_holds_is_hidden(self):
        secret = "Zq8vT2mXw4Lr7KpN"
        os.makedirs(os.path.join(self.hub, "app"))
        with open(os.path.join(self.hub, "app/.env"), "w") as f:
            f.write(f"SERVICE_PASSWORD={secret}\n")
        write(self.moved, claude_lines("s2") + [{"type": "user", "timestamp": "2026-11-21T10:02:00.000Z",
                                                 "message": {"content": f"it answers to {secret} now"}}])
        sbme.ingest(self.home, "here", more=[self.hub])
        self.assertEqual(self.ids(), ["here:claude:s1", "here:claude:s2"])
        text = " ".join(r[0] or "" for r in sbme.sql(self.home, "SELECT text FROM messages WHERE sid='here:claude:s2'")[1])
        self.assertIn("it answers to [hidden:", text)
        import lzma
        with lzma.open(os.path.join(self.home, "me/raw/claude/projects/-p/s2.jsonl.xz"), "rt") as f:
            self.assertNotIn(secret, text + f.read())

    def test_a_moved_session_goes_on_as_the_one_it_was(self):
        with tempfile.TemporaryDirectory() as t:       # the old machine indexed it at this path; ~/me here has that copy
            old = os.path.join(t, "old")
            sbme.ensure_dir(old)
            con = sbme.connect(sbme.db_path(old))
            sbme.store(con, "old", self.moved, sbme.parse(self.moved), sbme.hider(old))
            con.commit()
            con.close()
            lines = list(sbme.export_since(old, 0, "old"))
        sbme.ensure_dir(self.home)
        con = sbme.connect(sbme.db_path(self.home))
        sbme.import_lines(con, lines, sbme.hider(self.home))
        con.close()
        sid = self.ids()[0]
        self.assertTrue(sid.startswith("old:claude:"))
        r = sbme.ingest(self.home, "here", more=[self.hub])
        self.assertEqual((self.ids(), r["parsed"], r["skipped"]), (["here:claude:s1", sid], 1, 1))      # unchanged: not a second time
        self.assertFalse(os.path.exists(os.path.join(self.home, "me/raw/claude/projects/-p/s2.jsonl.xz")))
        write(self.moved, claude_lines("s2") + [{"type": "user", "timestamp": "2026-11-21T10:02:00.000Z",
                                                 "message": {"content": "and the giraffe"}}])
        os.utime(self.moved, (time.time() + 5, time.time() + 5))
        with mock.patch.object(sbme, "FRESH_S", -60):
            sbme.ingest(self.home, "here", more=[self.hub])
        self.assertEqual(self.ids(), ["here:claude:s1", sid])
        self.assertEqual([x[1] for x in sbme.search(self.home, "giraffe")], ["old"])
        # an agent of the second home, whose ~/me is a link to this one, does the same by hand
        os.symlink(os.path.join(self.home, "me"), os.path.join(self.hub, "me"))
        self.assertEqual((sbme.ingest(self.hub, "here")["errors"], self.ids()), (0, ["here:claude:s1", sid]))

    def test_both_t3s_threads(self):
        for home, env, tid, title in ((self.home, "envA", "a1", "Mine"), (self.hub, "envB", "b1", "Hub")):
            t3_store(home, env, tid, title)
        r = sbme.ingest(self.home, "here", more=[self.hub])
        self.assertEqual(r["t3"], {"threads": 2, "sessions": 2})
        self.assertEqual(sbme.sql(self.home, "SELECT title,link FROM t3_threads ORDER BY title")[1],
                         [("Hub", "t3-thread://v2/envB/b1"), ("Mine", "t3-thread://v2/envA/a1")])
        self.assertEqual(sbme.ingest(self.home, "here", more=[self.hub])["t3"], {"threads": 0, "sessions": 0})


def t3_store(home, env, tid, title):
    ud = os.path.join(home, ".t3/userdata")
    os.makedirs(ud)
    with open(os.path.join(ud, "environment-id"), "w") as f:
        f.write(env + "\n")
    t3 = sqlite3.connect(os.path.join(ud, "statev2.sqlite"))
    t3.executescript(f"""
        CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, default_provider TEXT,
          created_at TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT);
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT,
          updated_at TEXT, payload_json TEXT);
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT);
        CREATE TABLE orchestration_v2_projection_messages(message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, created_at TEXT,
          payload_json TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES('{tid}', 'p', '{title}', 'opencode', '2026-11-22T10:00:00Z',
          '2026-11-22T10:05:00Z', NULL, NULL, '{{}}');
        INSERT INTO orchestration_v2_projection_messages VALUES('m', '{tid}', 'user', '2026-11-22T10:00:01Z', '{{"text": "hello"}}');
    """)
    t3.commit()
    t3.close()


if __name__ == "__main__":
    unittest.main()
