"""`~/me`: each account's own searchable history of every agent session (prompts, replies, reasoning, tool calls)
plus per-session efficiency numbers, in one SQLite file: ~/me/agents.db, and an xz-compressed copy of the raw
transcripts in ~/me/raw/.

Why: Claude Code deletes its transcripts after 30 days (unless cleanupPeriodDays is raised), Codex and the others
keep theirs in different formats, and nobody can ask "why was my agent slow yesterday", "find the prompt where I
explained X" or "what was the agent thinking when it did Y" across all of them. This module reads the transcripts the
agents already write and keeps an indexed copy forever, plus an xz copy of every raw file so nothing is lost even when an
agent deletes its own transcripts.

Sources (read-only):
- Claude Code: ~/.claude/projects/*/*.jsonl, their subagents/*.jsonl (and tool-results/ files, raw archive only)
- Codex: ~/.codex/sessions/YYYY/MM/DD/*.jsonl and ~/.codex/archived_sessions/*.jsonl
- T3 Code: ~/.t3/userdata/statev2.sqlite: every thread's title, provider and link (table t3_threads), and the
  whole thread of providers that have no transcript here (OpenCode, Antigravity, ...): prompts, replies,
  reasoning, commands and their output, tool calls, file edits, searches, subagents (T3's turn items).

What is stored (agents.db):
- messages: user prompts and assistant replies in full; the model's reasoning as role 'thinking' (Claude Code
  thinking blocks in full, Codex reasoning summaries; Codex keeps raw reasoning encrypted, so keep_history() turns
  on readable summaries). All of it is in the full-text index; `box me search` leaves thinking out unless asked.
- tool_calls: name, a readable input (first 2,000 characters of the command / path / query), the output's first
  500 characters (full-text searchable through SQL LIKE), how long it took, whether it failed.
- tool_blobs: the full tool input (JSON) and full output, zlib-compressed, up to 256 KB each before compression,
  whenever they hold more than tool_calls does. `box me sql` has unz(blob) to read them.
- sessions: box, agent, model, folder, title, start/end, active time, counts, tokens.
- raw/: xz copies of every transcript file at its path relative to the home folder (raw/claude/projects/...,
  raw/codex/sessions/...), refreshed when the source's size or mtime changes, never deleted when the source goes.

Secrets are hidden before anything is stored or sent (lib/sbsecrets.py): transcripts being indexed (store), raw copies
(archive_raw), T3 titles, sessions from other machines and laptops (import_lines, so an older version there can't bring
them back) and what goes out (export_since). `clean` does the same to what was saved before. The agents' own transcripts
are never changed: they need them to resume.

Runs AS THE ACCOUNT (the janitor calls `box _me-tick` at the lowest priority every ~15 minutes; `box me ingest` by
hand). Incremental: a file is parsed and archived again only when its size or mtime changed; PARSER_VERSION bumps
re-parse every file once (the old rows stay until the new ones replace them, and a pass that runs out of time
continues on the next one). Other machines: `box me pull` copies the sessions the account's other machines indexed (over
the account's own fed SSH login) so one agents.db holds every machine. Stdlib only.
"""

import base64
import contextlib
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from datetime import datetime

import sbsecrets          # `kit()` puts it inside the laptop's copy: without it nothing here may run (fail closed)

try:
    import fcntl
except ImportError:       # Windows laptops: one job writes there, nothing to lock out
    fcntl = None

ME_DIR = "me"
DB_NAME = "agents.db"
RAW_DIR = "raw"
RAW_PRESET = 1            # xz -1: ~3.7x on real transcripts (gzip: ~2.4x; repeated base64 screenshots sit further
                          # apart than gzip's 32 KB window), ~15 MB/s on one core
SCHEMA_VERSION = 2
PARSER_VERSION = 6        # bump when parsing changes: every file is parsed again once
TOOL_IN_MAX = 2000
TOOL_OUT_MAX = 500
TOOL_FULL_MAX = 256 * 1024  # full tool input/output kept (compressed) up to this many characters
T3_ITEMS_VERSION = 1      # bump when ingest_t3 reads T3 threads differently: every T3 thread is read again once
ACTIVE_GAP = 300          # gaps shorter than this count as active time
FRESH_S = 20              # files written in the last FRESH_S seconds wait for the next pass
NICE = ("nice", "-n", "15", "ionice", "-c", "3")
T3_DB = os.path.join(".t3", "userdata", "statev2.sqlite")
T3_COVERED = {"claudeAgent": "claude", "codex": "codex"}  # providers whose own transcripts we already read

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, session TEXT, box TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY,          -- box:agent:session-id
  box TEXT, agent TEXT, session TEXT, parent TEXT, path TEXT, cwd TEXT, title TEXT, model TEXT,
  started REAL, ended REAL, wall_s REAL, active_s REAL, idle_gaps INTEGER,
  prompts INTEGER, tool_calls INTEGER, tool_s REAL, errors INTEGER, interrupts INTEGER, compactions INTEGER,
  out_tokens INTEGER, cache_read_tokens INTEGER, updated REAL);
CREATE INDEX IF NOT EXISTS sessions_started ON sessions(started);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, sid TEXT NOT NULL, seq INTEGER, ts REAL, role TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS messages_sid ON messages(sid);
CREATE TABLE IF NOT EXISTS tool_calls(
  id INTEGER PRIMARY KEY, sid TEXT NOT NULL, seq INTEGER, ts REAL, name TEXT, input TEXT, output TEXT,
  dur_s REAL, is_error INTEGER);
CREATE INDEX IF NOT EXISTS tool_calls_sid ON tool_calls(sid);
CREATE TABLE IF NOT EXISTS tool_blobs(
  sid TEXT NOT NULL, seq INTEGER NOT NULL, in_len INTEGER, out_len INTEGER, input_z BLOB, output_z BLOB,
  PRIMARY KEY(sid, seq));
CREATE TABLE IF NOT EXISTS t3_threads(
  box TEXT NOT NULL, thread_id TEXT NOT NULL, provider TEXT, native_id TEXT, sid TEXT, title TEXT, cwd TEXT,
  created REAL, updated REAL, updated_iso TEXT, archived REAL, deleted REAL, link TEXT,
  PRIMARY KEY(box, thread_id));
CREATE TABLE IF NOT EXISTS raw_files(    -- raw copies whose secrets are hidden, and by which version of the rules
  path TEXT PRIMARY KEY, mtime_ns INTEGER, rules INTEGER);
CREATE TABLE IF NOT EXISTS parts(        -- sessions from other machines: the sender's hash of each part stored (import_parts)
  sid TEXT NOT NULL, part TEXT NOT NULL, hash TEXT, PRIMARY KEY(sid, part));
CREATE INDEX IF NOT EXISTS t3_threads_native ON t3_threads(native_id);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(text, content='messages', content_rowid='id',
  tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
"""

AGENTS_MD = """# ~/me: you, your agents, your machines

This folder is about the person who owns this account. Use it when they ask about their own history, habits,
efficiency, inbox or boxes. It is private to them (mode 0700).

- `agents.db`: SQLite, every agent session on every machine they have (Claude Code, Codex, and T3 threads of other
  providers), kept forever. Tables: `sessions` (box, agent, model, cwd, title, started/ended as unix time, wall_s,
  active_s, prompts, tool_calls, tool_s, errors, interrupts, out_tokens), `messages` (sid, seq, ts, role
  user|assistant|thinking, text; full-text index `messages_fts`; thinking = the model's reasoning), `tool_calls`
  (sid, seq, ts, name, input, output (first 500 chars), dur_s, is_error), `tool_blobs` (sid, seq, in_len, out_len,
  input_z, output_z: full input/output, compressed; read with `unz(output_z)` in `box me sql`), `t3_threads`
  (thread_id, provider, native_id = the agent's session id, title, link).
  Query read-only: `box me sql "SELECT ..."` or `sqlite3 -readonly ~/me/agents.db`. Search: `box me search WORDS`
  (`--thinking` to include reasoning). `box me stats` shows size and counts. Ready-made queries: `queries.md`.
- `raw/`: xz copies of the agents' original transcript files (`xzcat raw/claude/projects/.../ID.jsonl.xz`), kept
  even after the agent deletes its own.
- Refreshed every ~15 minutes automatically (`box me ingest` and `box me pull` to do it now).
- Passwords, keys and tokens are hidden before anything is saved here: `[hidden:github-token:3fa9c1d2]` stands for one, and
  the same secret always has the same last part. The agents' own transcripts (`~/.claude`, `~/.codex`, T3) still hold them.
- Never paste their prompts anywhere outside this machine.
"""

QUERIES_MD = """# Ready-made queries for agents.db (run with `box me sql "..."`)

## Slowest sessions this week (wall vs active time)
SELECT datetime(started,'unixepoch','localtime') AS start, box, agent, round(wall_s/60) AS wall_min,
       round(active_s/60) AS active_min, tool_calls, errors, substr(title,1,60) AS title
FROM sessions WHERE started > strftime('%s','now','-7 days') ORDER BY wall_s DESC LIMIT 20;

## Where tool time went (by tool, last 7 days)
SELECT name, count(*) AS calls, round(sum(dur_s)/3600,1) AS hours, sum(is_error) AS errors
FROM tool_calls WHERE ts > strftime('%s','now','-7 days') GROUP BY name ORDER BY hours DESC LIMIT 20;

## Sleep / poll loops (time spent waiting in shell commands)
SELECT count(*) AS calls, round(sum(dur_s)/3600,1) AS hours FROM tool_calls
WHERE input LIKE '%sleep %' OR input LIKE '%until %' OR input LIKE '%--watch%';

## Most common failing commands
SELECT substr(input,1,80) AS cmd, count(*) AS n FROM tool_calls WHERE is_error=1
GROUP BY cmd ORDER BY n DESC LIMIT 20;

## Find a prompt I wrote
SELECT datetime(m.ts,'unixepoch','localtime'), s.box, substr(m.text,1,200) FROM messages_fts f
JOIN messages m ON m.id=f.rowid JOIN sessions s ON s.id=m.sid
WHERE messages_fts MATCH 'machina AND rules' AND m.role='user' ORDER BY m.ts DESC LIMIT 20;

## What was the agent thinking (reasoning that mentions a word)
SELECT datetime(m.ts,'unixepoch','localtime'), s.agent, substr(m.text,1,300) FROM messages_fts f
JOIN messages m ON m.id=f.rowid JOIN sessions s ON s.id=m.sid
WHERE messages_fts MATCH 'deploy' AND m.role='thinking' ORDER BY m.ts DESC LIMIT 20;

## A whole session in order (prompts, reasoning, replies)
SELECT seq, role, substr(text,1,300) FROM messages WHERE sid='BOX:claude:SESSION-ID' ORDER BY seq;

## Full output of a tool call (tool_calls.output is only the first 500 characters)
SELECT t.name, t.input, b.out_len, unz(b.output_z) FROM tool_calls t
JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq WHERE t.sid='BOX:claude:SESSION-ID' AND t.seq=12;

## T3 thread for a session (title and link)
SELECT t.title, t.link, t.provider FROM t3_threads t JOIN sessions s ON s.session=t.native_id
WHERE s.id='BOX:claude:SESSION-ID';

## Usage per day
SELECT date(started,'unixepoch','localtime') AS day, count(*) AS sessions, round(sum(active_s)/3600,1) AS active_h,
       sum(out_tokens) AS out_tokens FROM sessions GROUP BY day ORDER BY day DESC LIMIT 30;
"""

# sha256 of every guide text ever shipped: a file still matching one was never edited, so it is safe to refresh
# (tests/test_me.py fails when the current texts aren't in it: add their hashes whenever they change)
OLD_GUIDES = {"e67e2ff10aea32d1d22f2e2691033db6ad5c6ac5152520021a7a3ef3d8bf914d",   # AGENTS.md
              "7abf33f7262628897cbc48c61dc9fd7307a93fd4841183f0e3c4fba9e8607f0b",   # AGENTS.md, schema 1
              "1ac62e9ae4c7449a01da7e4592dafb5e78ac5a71d984ebdf5b03e93a751c67b9",   # AGENTS.md
              "9a45b9724efd39dd367838425fc42a049d54b24c8b3573efc3462de4ace40af3",   # AGENTS.md
              "366e2c7ec7d3e1d29b2c8e4e8b684ca4ec003dbd7d5be6a0512b66d208370b57",   # queries.md, schema 1
              "91047a7ab5d371ec6ed23dd0ea82deb79d555f1fe978a63f61216308a86c7bd6"}   # queries.md


def me_dir(home=None):
    return os.path.join(home or os.path.expanduser("~"), ME_DIR)


def db_path(home=None):
    return os.path.join(me_dir(home), DB_NAME)


def raw_dir(home=None):
    return os.path.join(me_dir(home), RAW_DIR)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def ensure_dir(home=None):
    """~/me (0700) with its guide files. A guide is (re)written only when missing or still exactly a text we shipped
    earlier: never overwrites one the user or their agent edited."""
    d = me_dir(home)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    for name, text in (("AGENTS.md", AGENTS_MD), ("queries.md", QUERIES_MD)):
        p = os.path.join(d, name)
        try:
            with open(p, "rb") as f:
                if _sha(f.read()) not in OLD_GUIDES:
                    continue
        except FileNotFoundError:
            pass
        tmp = p + ".sbme-tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, p)
    link = os.path.join(d, "CLAUDE.md")
    if not os.path.lexists(link):
        os.symlink("AGENTS.md", link)
    return d


def migrate(con):
    """Bring an older agents.db up to date (idempotent; every new table is CREATE IF NOT EXISTS in SCHEMA). A newer
    parser marks every file as changed so the next passes parse it again (old rows stay until replaced)."""
    row = con.execute("SELECT v FROM meta WHERE k='parser'").fetchone()
    if not row or int(row[0]) < PARSER_VERSION:
        with con:
            con.execute("UPDATE files SET size=-1")
            con.execute("INSERT OR REPLACE INTO meta VALUES('parser', ?)", (str(PARSER_VERSION),))
    row = con.execute("SELECT v FROM meta WHERE k='t3_items'").fetchone()
    if not row or int(row[0]) < T3_ITEMS_VERSION:
        with con:
            con.execute("DELETE FROM meta WHERE k LIKE 't3_since:%'")
            con.execute("INSERT OR REPLACE INTO meta VALUES('t3_items', ?)", (str(T3_ITEMS_VERSION),))
    con.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
    con.commit()


def unz(b):
    """zlib blob -> text (registered as SQL function unz() for `box me sql`)."""
    if b is None:
        return None
    try:
        return zlib.decompress(b).decode("utf-8", "replace")
    except (zlib.error, TypeError):
        return None


LOCK_WAIT = 3000          # s a writer waits for `clean` to put the new file in place (well under a minute)


class _Con(sqlite3.Connection):
    """Writers hold a shared lock on ~/me/.lock while connected, so `clean` never swaps the file under one."""
    lock = None

    def close(self):
        super().close()
        if self.lock:
            self.lock.close()
            self.lock = None


def _lock(folder, exclusive=False, wait=LOCK_WAIT):
    """An open, locked ~/me/.lock (close it to let go). TimeoutError when it stays taken."""
    f = open(os.path.join(folder, ".lock"), "a")
    end = time.time() + wait
    while fcntl:
        try:
            fcntl.flock(f, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() >= end:
                f.close()
                raise TimeoutError("~/me is being cleaned or indexed by another command")
            time.sleep(0.5)
    return f


def connect(path, readonly=False):
    if readonly:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        held = _lock(os.path.dirname(path))
        new = not os.path.exists(path)
        con = sqlite3.connect(path, timeout=30, factory=_Con)
        con.lock = held
        if new:
            os.chmod(path, 0o600)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA)
        migrate(con)
        if new:                # nothing in it from before secrets were hidden
            con.execute("INSERT OR REPLACE INTO meta VALUES('hidden', ?)", (str(sbsecrets.RULES_VERSION),))
            con.commit()
    con.create_function("unz", 1, unz, deterministic=True)
    return con


# ---------- parsing (pure: path -> session dict) ----------

def _ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in c
                         if not isinstance(x, dict) or x.get("type") in (None, "text", "input_text", "output_text"))
    return "" if c is None else str(c)


def _cut(s, n):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "…"


def _desc(inp):
    if not isinstance(inp, dict):
        return _cut(inp, TOOL_IN_MAX)
    for k in ("command", "cmd", "file_path", "pattern", "url", "query", "prompt", "description"):
        if isinstance(inp.get(k), str):
            return _cut(inp[k], TOOL_IN_MAX)
    return _cut(inp, TOOL_IN_MAX)


def _tool(seq, ts, name, inp):
    """A tool call: readable input for tool_calls, plus the full input whenever it says anything more (a timeout,
    an offset, the rest of an edit)."""
    desc = _desc(inp)
    full = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
    tc = {"seq": seq, "ts": ts, "name": name, "input": desc, "output": "", "dur_s": None, "is_error": 0,
          "full_in": None, "in_len": len(full), "full_out": None, "out_len": 0}
    only = isinstance(inp, dict) and len(inp) == 1 and next(iter(inp.values())) == desc   # nothing more to say
    if full != desc and not only:
        tc["full_in"] = full[:TOOL_FULL_MAX]
    return tc


def _set_output(tc, txt):
    tc["output"] = _cut(txt, TOOL_OUT_MAX)
    tc["out_len"] = len(txt)
    tc["full_out"] = txt[:TOOL_FULL_MAX] if len(txt) > TOOL_OUT_MAX else None


def _new(agent, path):
    return {"agent": agent, "session": os.path.basename(path)[:-6], "messages": [], "tools": [], "title": None,
            "cwd": None, "model": None, "interrupts": 0, "compactions": 0, "out_tokens": 0, "cache_read_tokens": 0,
            "times": []}


def parse_claude(path):
    s = _new("claude", path)
    if os.sep + "subagents" + os.sep in path:   # <session>/subagents/[workflows/wf_*/]agent-*.jsonl
        s["parent"] = os.path.basename(path.split(os.sep + "subagents" + os.sep)[0])
        s["agent"] = "claude-sub"
    calls = {}
    seq = 0
    with open(path, errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            ty = e.get("type")
            if ty == "custom-title":
                s["title"] = e.get("customTitle") or s["title"]
            elif ty == "summary" and not s["title"]:
                s["title"] = e.get("summary")
            if e.get("cwd") and not s["cwd"]:
                s["cwd"] = e["cwd"]
            if e.get("isCompactSummary"):
                s["compactions"] += 1
            t = _ts(e.get("timestamp"))
            m = e.get("message") if isinstance(e.get("message"), dict) else {}
            if ty == "assistant":
                if t:
                    s["times"].append(t)
                u = m.get("usage") or {}
                s["out_tokens"] += u.get("output_tokens") or 0
                s["cache_read_tokens"] += u.get("cache_read_input_tokens") or 0
                if m.get("model") and m["model"] != "<synthetic>":
                    s["model"] = m["model"]
                for c in m.get("content") or []:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_use":
                        seq += 1
                        tc = _tool(seq, t, c.get("name"), c.get("input"))
                        calls[c.get("id")] = tc
                        s["tools"].append(tc)
                    elif c.get("type") == "text" and c.get("text", "").strip():
                        seq += 1
                        s["messages"].append({"seq": seq, "ts": t, "role": "assistant", "text": c["text"]})
                    elif c.get("type") == "thinking" and isinstance(c.get("thinking"), str) and c["thinking"].strip():
                        seq += 1      # redacted_thinking is encrypted: nothing readable to keep
                        s["messages"].append({"seq": seq, "ts": t, "role": "thinking", "text": c["thinking"]})
            elif ty == "user":
                if t:
                    s["times"].append(t)
                c = m.get("content")
                items = [{"type": "text", "text": c}] if isinstance(c, str) else (c if isinstance(c, list) else [])
                for x in items:
                    if not isinstance(x, dict):
                        continue
                    if x.get("type") == "tool_result":
                        tc = calls.get(x.get("tool_use_id"))
                        if tc:
                            _set_output(tc, _text(x.get("content")))
                            tc["is_error"] = 1 if x.get("is_error") else 0
                            if t and tc["ts"]:
                                tc["dur_s"] = round(max(0.0, t - tc["ts"]), 1)
                    elif x.get("type") == "text":
                        tx = x.get("text") or ""
                        if "[Request interrupted" in tx:
                            s["interrupts"] += 1
                        elif tx.strip() and not e.get("isMeta") and _is_prompt(tx):
                            seq = _add_prompt(s, seq, t, tx)
            elif ty == "attachment" and isinstance(e.get("attachment"), dict) \
                    and e["attachment"].get("type") == "queued_command":
                # a prompt typed while the agent was busy: stored only as this attachment, never as a user entry
                a = e["attachment"]
                pr = a.get("prompt")
                tx = pr if isinstance(pr, str) else "\n".join(
                    x.get("text") or "" for x in pr if isinstance(x, dict) and x.get("type") == "text") \
                    if isinstance(pr, list) else ""
                if t:
                    s["times"].append(t)
                if tx.strip() and not a.get("origin") and _is_prompt(tx):
                    seq = _add_prompt(s, seq, t, tx)
    return s


def _is_prompt(tx):
    """A person's prompt, not harness text (<task-notification>, <command-name>, <local-command-stdout>, ...); a
    pasted block counts: people paste text."""
    tx = tx.lstrip()
    return not tx.startswith("<") or tx.startswith("<pasted_content")


def _add_prompt(s, seq, t, tx):
    """Append a user prompt unless the same text was just stored (a queued prompt later replayed as a user entry)."""
    recent = [m["text"] for m in s["messages"][-6:] if m["role"] == "user"]
    if tx in recent:
        return seq
    seq += 1
    s["messages"].append({"seq": seq, "ts": t, "role": "user", "text": tx})
    return seq


# Codex's command results: older text ("Process exited with code 1"), now JSON chunks ("exit_code":1) or "Exit code: 1".
# Not "^Error:": a command that succeeded can print such a line.
_ERR_RE = re.compile(r'(exit code|Process exited with code):? [1-9]|"exit_code"\s*:\s*[1-9]|Script failed', re.I | re.M)
# what Codex puts in as user messages that nobody typed: the rules file and its environment notes
CODEX_INJECTED = ("# AGENTS.md instructions", "<environment_context>", "<user_instructions>")


def _texts(items):
    """Text parts of a reasoning summary/content list (dicts with "text", or plain strings)."""
    out = []
    for x in items if isinstance(items, list) else []:
        tx = x.get("text") if isinstance(x, dict) else x
        if isinstance(tx, str) and tx.strip():
            out.append(tx)
    return "\n\n".join(out)


def parse_codex(path):
    s = _new("codex", path)
    calls = {}
    seq = 0
    reasoned = False      # saw readable reasoning in response_items (the record of truth)
    meta_seen = False
    ev_reasoning = []     # reasoning seen only in event_msgs: used when the response_items had none
    with open(path, errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            ty = e.get("type")
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            pt = p.get("type")
            t = _ts(e.get("timestamp"))
            if ty in ("session_meta", "turn_context"):
                s["cwd"] = s["cwd"] or p.get("cwd")
                s["model"] = p.get("model") or s["model"]
                # Only the first session_meta names this file's session: a helper agent's file (Codex
                # subagent) goes on with a copy of its parent's history, parent's session_meta included.
                if ty == "session_meta" and p.get("id") and not meta_seen:
                    meta_seen = True
                    s["session"] = p["id"]
                    src = p.get("source")
                    spawn = ((src.get("subagent") or {}).get("thread_spawn") or {}) \
                        if isinstance(src, dict) and isinstance(src.get("subagent"), dict) else {}
                    if spawn.get("parent_thread_id"):
                        s["parent"] = spawn["parent_thread_id"]
            if ty == "compacted" or pt == "context_compacted":
                s["compactions"] += 1
            if pt == "turn_aborted":
                s["interrupts"] += 1
            if pt == "token_count":
                tot = ((p.get("info") or {}).get("total_token_usage") or {})
                s["out_tokens"] = tot.get("output_tokens") or s["out_tokens"]
                s["cache_read_tokens"] = tot.get("cached_input_tokens") or s["cache_read_tokens"]
            if ty == "event_msg":
                txt = ""
                if pt in ("agent_reasoning", "agent_reasoning_raw_content"):
                    txt = p.get("text") if isinstance(p.get("text"), str) else ""
                elif pt == "item_completed" and isinstance(p.get("item"), dict) \
                        and p["item"].get("type") in ("Reasoning", "reasoning"):
                    it = p["item"]
                    txt = _texts(it.get("summary_text")) or _texts(it.get("raw_content"))
                if txt.strip():
                    seq += 1
                    ev_reasoning.append({"seq": seq, "ts": t, "role": "thinking", "text": txt})
                continue
            if ty != "response_item":
                continue
            if t:
                s["times"].append(t)
            if pt in ("function_call", "custom_tool_call", "local_shell_call"):
                a = p.get("arguments") or p.get("input") or p.get("action") or ""
                if isinstance(a, str) and a.startswith("{"):
                    try:
                        a = json.loads(a)
                    except ValueError:
                        pass
                seq += 1
                tc = _tool(seq, t, p.get("name") or "shell", a)
                calls[p.get("call_id")] = tc
                s["tools"].append(tc)
            elif pt in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                tc = calls.get(p.get("call_id"))
                if tc:
                    o = p.get("output")
                    txt = o if isinstance(o, str) else _text(o)
                    _set_output(tc, txt)
                    tc["is_error"] = 1 if _ERR_RE.search(txt[:600]) else 0
                    if t and tc["ts"]:
                        tc["dur_s"] = round(max(0.0, t - tc["ts"]), 1)
            elif pt == "reasoning":
                txt = _texts(p.get("summary"))
                raw = _texts([x for x in (p.get("content") or []) if isinstance(x, dict)
                              and x.get("type") in ("reasoning_text", "text")])
                txt = "\n\n".join(x for x in (txt, raw) if x)
                if txt:
                    reasoned = True
                    seq += 1
                    s["messages"].append({"seq": seq, "ts": t, "role": "thinking", "text": txt})
            elif pt == "message":
                role = p.get("role")
                txt = _text(p.get("content"))
                if role == "user" and txt.strip() and _is_prompt(txt) and not txt.lstrip().startswith(CODEX_INJECTED):
                    seq += 1
                    s["messages"].append({"seq": seq, "ts": t, "role": "user", "text": txt})
                elif role == "assistant" and txt.strip():
                    seq += 1
                    s["messages"].append({"seq": seq, "ts": t, "role": "assistant", "text": txt})
    if ev_reasoning and not reasoned:
        s["messages"] = sorted(s["messages"] + ev_reasoning, key=lambda m: m["seq"])
    return s


def summarize(s):
    """Fill the per-session numbers from the parsed lists."""
    times = sorted(t for t in s.pop("times") if t)
    gaps = [b - a for a, b in zip(times, times[1:])]
    s["started"] = times[0] if times else None
    s["ended"] = times[-1] if times else None
    s["wall_s"] = round(times[-1] - times[0], 1) if times else 0
    s["active_s"] = round(sum(g for g in gaps if g < ACTIVE_GAP), 1)
    s["idle_gaps"] = sum(1 for g in gaps if g >= ACTIVE_GAP)
    s["prompts"] = sum(1 for m in s["messages"] if m["role"] == "user")
    s["tool_calls"] = len(s["tools"])
    s["tool_s"] = round(sum(tc["dur_s"] or 0 for tc in s["tools"]), 1)
    s["errors"] = sum(tc["is_error"] for tc in s["tools"])
    return s


def parse(path):
    s = parse_codex(path) if f"{os.sep}.codex{os.sep}" in path else parse_claude(path)
    return summarize(s)


# ---------- hiding secrets ----------

_HIDERS = {}


def hider(home=None, more=()):
    """This account's Hider: its tag key and the secrets its own files hold, in its `more` homes too (read once per run, kept in
    memory only)."""
    home = home or os.path.expanduser("~")
    d = sbsecrets.ensure_key(me_dir(home))
    h = _HIDERS.get((home, d["key"], tuple(more)))
    if not h:
        held, h_where = sbsecrets.held_values(home)
        for other in more:
            vals, where = sbsecrets.held_values(other)
            for v, kind in vals.all.items():
                held.add(v, kind)
            h_where = {**where, **h_where}
        held.add(d["key"], "held")
        h = _HIDERS[(home, d["key"], tuple(more))] = sbsecrets.Hider(bytes.fromhex(d["key"]), held)
        h.where = h_where
    return h


def agree_key(home, asks):
    """One tag key on all of a person's machines, so the same secret has the same tag everywhere. `asks`: functions that return
    another machine's key ({"key", "made"}) or None. The oldest key wins; after a day a machine's key is settled."""
    folder = me_dir(home)
    mine = sbsecrets.load_key(folder)
    if mine and time.time() - mine["made"] > 86400:
        return mine
    best = mine
    for ask in asks:
        try:
            d = ask()
            if isinstance(d, dict) and isinstance(d.get("made"), (int, float)) and len(bytes.fromhex(d["key"])) >= 32 \
                    and (best is None or (d["made"], d["key"]) < (best["made"], best["key"])):
                best = {"key": d["key"], "made": d["made"]}
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            continue
    if best and best is not mine:
        sbsecrets.save_key(folder, best)
    return best or sbsecrets.ensure_key(folder)


def ssh_key_asks(dests, ssh_opts=()):
    """For agree_key: ask each `ssh DEST box _me-key`."""
    def ask(dest):
        r = subprocess.run(["ssh", *ssh_opts, dest, "box", "_me-key"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=30)
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
    return [lambda d=d: ask(d) for d in dests]


def _short(h, short, full, spans, values):
    """A cut-down text (tool_calls.input/output) of `full`, with the same stretches hidden, also one the cut went through."""
    if not short or not full:
        return h.hide(short, extra=(values,))
    head = short[:-1] if short.endswith("…") else short
    if full.startswith(head):
        return h.apply(short, [(a, min(b, len(head)), k, v) for a, b, k, v in spans if a < len(head)])
    return h.hide(short, extra=(values,))


def hide_session(h, s, known=None):
    """Hide the secrets in one session, in place: {"title", "cwd", "path", "messages": [{"text"}], "tools": [{"input", "output",
    "full_in", "full_out"}]}. What is found anywhere in it is then hidden everywhere in it. `known`: a sbsecrets.Tagged with secrets
    hidden in this session before. Returns the Values it learned (in memory only)."""
    learned = sbsecrets.Values()

    def find(t):
        spans = h.find(t, extra=(known,) if known and known.all else ()) if isinstance(t, str) else []
        for _, _, k, v in spans:
            if sbsecrets.teachable(k, v):
                learned.add(v, k)
        return spans

    for m in s["messages"]:
        m["text"] = h.apply(m["text"], find(m["text"]))
    for t in s["tools"]:
        for short, full in (("input", "full_in"), ("output", "full_out")):
            if not t.get(full):
                t[short] = h.apply(t[short], find(t[short]))
                continue
            spans = find(t[full])
            own = sbsecrets.Values()
            for _, _, k, v in spans:
                own.add(v, k)
            t[short] = _short(h, t[short], t[full], spans, own)
            t[full] = h.apply(t[full], spans)
    for k in ("title", "cwd", "path"):
        s[k] = h.apply(s[k], find(s[k])) if s.get(k) else s.get(k)
    if learned.all:
        again = [(m, "text") for m in s["messages"]] + [(s, k) for k in ("title", "cwd", "path")] \
            + [(t, k) for t in s["tools"] for k in ("input", "output", "full_in", "full_out")]
        for d, k in again:
            if d.get(k) and learned.maybe(d[k]):
                d[k] = h.apply(d[k], h.find_values(d[k], learned))
    return learned


# ---------- storing ----------

def sources(home):
    out = []
    root = os.path.join(home, ".claude", "projects")
    for dp, dns, fns in os.walk(root):
        out += [os.path.join(dp, f) for f in fns if f.endswith(".jsonl")]
    for sub in ("sessions", "archived_sessions"):
        for dp, dns, fns in os.walk(os.path.join(home, ".codex", sub)):
            out += [os.path.join(dp, f) for f in fns if f.endswith(".jsonl")]
    return out


def more_homes(home, setting):
    """ME_MORE_HOMES (folders, space-separated) -> the ones to read too: a second home of the same account, like a T3 that moved here
    from another machine and kept its old home folder. Only real folders this account owns, outside its own home."""
    out = []
    for p in str(setting or "").split():
        try:
            real = os.path.realpath(p)
            if os.path.isabs(p) and real == os.path.normpath(p) and os.path.isdir(p) and os.stat(p).st_uid == os.getuid() \
                    and os.path.commonpath([real, os.path.realpath(home)]) not in (real, os.path.realpath(home)) and real not in out:
                out.append(real)
        except (OSError, ValueError):
            continue
    return out


def moved_in(con, home, root, box):
    """{transcript path: (box, indexed at)} of sessions another machine indexed at the very path they have here, for a `root` that isn't
    the home ~/me belongs to. Such a session goes on as the one it was, instead of showing up a second time."""
    if os.path.realpath(root) == os.path.dirname(os.path.realpath(me_dir(home))):
        return {}
    return {p: (b, at) for p, b, at in con.execute("SELECT path,box,max(updated) FROM sessions WHERE box<>? GROUP BY path", (box,))}


def raw_sources(home):
    """What the raw archive keeps: every transcript, plus Claude Code's saved large tool outputs (tool-results/)."""
    out = sources(home)
    for dp, dns, fns in os.walk(os.path.join(home, ".claude", "projects")):
        if os.path.basename(dp) == "tool-results":
            out += [os.path.join(dp, f) for f in fns]
    return out


def _z(s):
    return zlib.compress(s.encode("utf-8", "replace"), 6) if s else None


def _write(con, h, d, parts=None):
    """THE one place that writes a session's rows, wherever they come from: it hides the secrets itself (tests/test_me_secrets.py
    fails when another function writes these tables). `d`: the SESSION_COLS, "messages" and "tools" with their full texts in "full_in"
    and "full_out". `parts`: only these parts of the session (seq // BLOCK) are replaced; the rest stays as it was stored."""
    sid, rest, known = d["id"], [], None
    if parts is not None:
        # what stays knows secrets by their tags; what comes may teach some that stand bare in what stays
        def stays(q):
            return [r[1:] for r in con.execute(q, (sid,)) if r[0] // BLOCK not in parts]
        rest = [("messages", "text", i, t) for i, t in stays("SELECT seq, id, text FROM messages WHERE sid=?")]
        for i, a, b in stays("SELECT seq, id, input, output FROM tool_calls WHERE sid=?"):
            rest += [("tool_calls", "input", i, a), ("tool_calls", "output", i, b)]
        for i, a, b in stays("SELECT seq, rowid, input_z, output_z FROM tool_blobs WHERE sid=?"):
            rest += [("tool_blobs", "input_z", i, unz(a)), ("tool_blobs", "output_z", i, unz(b))]
        known = sbsecrets.Tagged(h, {m[2]: m[1] for *_, t in rest if t for m in sbsecrets.MARK.finditer(t)})
    learned = hide_session(h, d, known)        # before the first write: it can take a while, and a write locks the others out
    for t in ("messages", "tool_calls", "tool_blobs", "parts"):
        if parts is None:
            con.execute(f"DELETE FROM {t} WHERE sid=?", (sid,))
        elif t != "parts":
            con.executemany(f"DELETE FROM {t} WHERE sid=? AND seq>=? AND seq<?", [(sid, k * BLOCK, k * BLOCK + BLOCK) for k in parts])
    for table, col, i, t in rest if learned.all else ():
        new = h.apply(t, h.find_values(t, learned)) if t and learned.maybe(t) else t
        if new != t and table == "messages":          # its index follows inserts and deletes, not updates
            row = con.execute("SELECT id,sid,seq,ts,role FROM messages WHERE id=?", (i,)).fetchone()
            con.execute("DELETE FROM messages WHERE id=?", (i,))
            con.execute("INSERT INTO messages VALUES(?,?,?,?,?,?)", (*row, new))
        elif new != t:
            con.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (_z(new) if table == "tool_blobs" else new, i))
    con.execute(f"INSERT OR REPLACE INTO sessions VALUES({','.join('?' * len(SESSION_COLS))})", [d.get(c) for c in SESSION_COLS])
    con.executemany("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,?,?,?,?)",
                    [(sid, m["seq"], m["ts"], m["role"], m["text"]) for m in d["messages"]])
    con.executemany("INSERT INTO tool_calls(sid,seq,ts,name,input,output,dur_s,is_error) VALUES(?,?,?,?,?,?,?,?)",
                    [(sid, t["seq"], t["ts"], t["name"], t["input"], t["output"], t["dur_s"], t["is_error"]) for t in d["tools"]])
    con.executemany("INSERT OR REPLACE INTO tool_blobs VALUES(?,?,?,?,?,?)",
                    [(sid, t["seq"], t.get("in_len"), t.get("out_len"), _z(t.get("full_in")), _z(t.get("full_out")))
                     for t in d["tools"] if t.get("full_in") or t.get("full_out")])


def store(con, box, path, s, h):
    """Store a parsed session."""
    sid = f"{box}:{s['agent']}:{s['session']}"
    d = {**s, "id": sid, "box": box, "path": path, "updated": time.time(), "tool_calls": s["tool_calls"]}
    _write(con, h, d)
    return sid


def _left(deadline):
    return deadline is None or time.time() < deadline


RAW_CHUNK = 4 << 20


def _chunks(f):
    """A transcript (JSON lines) line by line, any other text in pieces of ~4 MB that end at a line end and not inside a key."""
    line = f.readline()
    if line.startswith("{"):
        while line:
            yield line
            line = f.readline()
        return
    buf, n = [], 0
    while line:
        buf.append(line)
        n += len(line)
        if n >= RAW_CHUNK and ("-----BEGIN" not in "".join(buf[-300:]) or n > 2 * RAW_CHUNK):
            yield "".join(buf)
            buf, n = [], 0
        line = f.readline(RAW_CHUNK)
    yield "".join(buf)


def hide_raw(h, src, dst, extra=()):
    """Write the raw transcript `src` (a binary file object) to `dst` (a binary file object), xz-compressed, secrets hidden.
    Bytes that aren't UTF-8 pass through unchanged. Returns (whether anything was hidden, sha256 of the text written)."""
    learned, changed, sha = sbsecrets.Values(), False, hashlib.sha256()
    fi = io.TextIOWrapper(src, encoding="utf-8", errors="surrogateescape", newline="")
    with tempfile.SpooledTemporaryFile(32 << 20, dir=os.path.dirname(dst.name)) as mid:
        for part in _chunks(fi):
            spans = h.find(part, extra=extra)
            for _, _, k, v in spans:
                if sbsecrets.teachable(k, v):
                    learned.add(v, k)
            new = h.apply(part, spans)
            if not sbsecrets.only_hidden(part, new):
                raise ValueError("hiding changed more than secrets")
            changed = changed or bool(spans)
            b = new.encode("utf-8", "surrogateescape")
            mid.write(len(b).to_bytes(8, "big") + b)
        fi.detach()
        mid.seek(0)
        with lzma.LZMAFile(dst, "wb", preset=RAW_PRESET) as fo:
            while n := mid.read(8):
                b = mid.read(int.from_bytes(n, "big"))
                if learned.all:
                    t = b.decode("utf-8", "surrogateescape")
                    if learned.maybe(t):
                        new = h.apply(t, h.find_values(t, learned))
                        if not sbsecrets.only_hidden(t, new):
                            raise ValueError("hiding changed more than secrets")
                        b = new.encode("utf-8", "surrogateescape")
                sha.update(b)
                fo.write(b)
    return changed, sha.hexdigest()


def archive_raw(home, h, con, deadline=None, known=None):
    """xz copy, secrets hidden, of every raw transcript into ~/me/raw/<path relative to home, leading dot dropped>.xz. A copy is
    made again when the source's mtime differs from the copy's (the copy carries the source's mtime); copies are
    never deleted, so the archive outlives the agents' own cleanup. `known` = {home to read: moved_in()}: what another machine
    archived before it moved here stays in that machine's archive. Returns {"files", "copied", "mb_in"}."""
    root = raw_dir(home)
    rep = {"files": 0, "copied": 0, "mb_in": 0.0}
    now = time.time()
    os.makedirs(root, mode=0o700, exist_ok=True)     # ~/me is 0700 already; the archive is too
    os.chmod(root, 0o700)
    made = set()
    for base, src in ((base, src) for base in (known or {home: {}}) for src in raw_sources(base)):
        if not _left(deadline):
            rep["partial"] = True
            break
        rep["files"] += 1
        rel = os.path.relpath(src, base)
        dst = os.path.join(root, rel.lstrip(".")) + ".xz"
        try:
            st = os.stat(src)
            if st.st_mtime > now - FRESH_S:
                continue
            of = src if src.endswith(".jsonl") else os.path.dirname(os.path.dirname(src)) + ".jsonl"      # tool-results/ of a session
            if known and st.st_mtime <= known[base].get(of, ("", 0))[1]:
                continue
            try:
                if os.stat(dst).st_mtime_ns == st.st_mtime_ns:
                    continue
            except FileNotFoundError:
                pass
            d = os.path.dirname(dst)
            if d not in made:
                os.makedirs(d, mode=0o700, exist_ok=True)
                made.add(d)
            tmp = dst + ".sbme-tmp"
            with open(src, "rb") as fi, open(tmp, "wb") as raw:
                os.chmod(tmp, 0o600)
                hide_raw(h, fi, raw)
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, dst)
            con.execute("INSERT OR REPLACE INTO raw_files VALUES(?,?,?)", (os.path.relpath(dst, root), st.st_mtime_ns, sbsecrets.RULES_VERSION))
            con.commit()
            rep["copied"] += 1
            rep["mb_in"] += st.st_size / 1e6
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the rest; never the message: it could quote the text
            print(f"me raw: {src}: {type(e).__name__}", file=sys.stderr)
    rep["mb_in"] = round(rep["mb_in"], 1)
    return rep


def _t3_rows(t3, since):
    return t3.execute("""
        SELECT t.thread_id, t.title, t.default_provider, t.created_at, t.updated_at, t.archived_at, t.deleted_at,
               coalesce(CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.worktreePath') END,
                        p.workspace_root),
               (SELECT CASE WHEN json_valid(pt.payload_json)
                            THEN json_extract(pt.payload_json, '$.nativeThreadRef.nativeId') END
                  FROM orchestration_v2_projection_provider_threads pt
                 WHERE pt.thread_id = t.thread_id ORDER BY pt.updated_at DESC LIMIT 1)
          FROM orchestration_v2_projection_threads t LEFT JOIN projection_projects p ON p.project_id = t.project_id
         WHERE t.updated_at > ? ORDER BY t.updated_at""", (since,)).fetchall()


def _t3_item_call(seq, t, ty, p):
    """One T3 work item (a provider's tool call, as T3 records it for every provider) -> a tool call, or None."""
    if ty == "command_execution":
        tc = _tool(seq, t, "command", {"command": p.get("input") or p.get("title") or ""})
        out = p.get("output")
        bad = p.get("exitCode") not in (None, 0)
    elif ty == "dynamic_tool":
        tc = _tool(seq, t, p.get("toolName") or "tool", p.get("input") if p.get("input") is not None else "")
        out = p.get("output")
        bad = False
    elif ty == "file_change":
        inp = {k: v for k, v in p.items() if k in ("fileName", "oldStr", "newStr", "content", "diff", "changes")}
        tc = _tool(seq, t, "file_change", {"file_path": p.get("fileName") or "", **inp})
        out = p.get("output")
        bad = False
    elif ty in ("file_search", "web_search"):
        q = p.get("pattern") or " | ".join(x for x in (p.get("patterns") or []) if isinstance(x, str))
        tc = _tool(seq, t, ty, {"pattern": q or p.get("title") or ""})
        out = "\n".join((r.get("preview") or r.get("url") or r.get("fileName") or "") if isinstance(r, dict) else str(r)
                        for r in (p.get("results") or []))
        bad = False
    elif ty == "subagent":
        tc = _tool(seq, t, "subagent", {"description": p.get("title") or "", "prompt": p.get("prompt") or ""})
        out = p.get("result") or p.get("output") or p.get("childThreadId")
        bad = False
    else:
        return None
    if out is not None:
        _set_output(tc, out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
    tc["is_error"] = 1 if bad or p.get("status") == "failed" else 0
    t0, t1 = _ts(p.get("startedAt")), _ts(p.get("completedAt"))
    if t0 and t1:
        tc["dur_s"] = round(max(0.0, t1 - t0), 1)
    return tc


def _t3_thread_items(t3, tid, s):
    """A thread of a provider whose own transcripts we don't read: T3's turn items in order: prompts, replies,
    reasoning, commands with their output, tool calls, file edits, searches, subagents, errors. Falls back to the
    plain message list on a T3 without turn items."""
    try:
        rows = t3.execute("SELECT type, payload_json FROM orchestration_v2_projection_turn_items "
                          "WHERE thread_id=? AND json_valid(payload_json) ORDER BY ordinal, turn_item_id",
                          (tid,)).fetchall()
    except sqlite3.Error:
        rows = []
    seq = 0
    for ty, pj in rows:
        try:
            p = json.loads(pj)
        except ValueError:
            continue
        if not isinstance(p, dict):
            continue
        t = _ts(p.get("startedAt") or p.get("updatedAt"))
        if t:
            s["times"].append(t)
        role = {"user_message": "user", "assistant_message": "assistant", "reasoning": "thinking"}.get(ty)
        if role:
            tx = p.get("text")
            if isinstance(tx, str) and tx.strip():
                seq += 1
                s["messages"].append({"seq": seq, "ts": t, "role": role, "text": tx})
            continue
        if ty == "error":       # kept as a reply, marked, so a search finds it next to the turn it ended
            tx = p.get("message") or p.get("text") or json.dumps(p.get("failure") or p.get("error") or "")
            seq += 1
            s["messages"].append({"seq": seq, "ts": t, "role": "assistant", "text": f"[error] {tx}"})
            continue
        if ty == "run_interrupt_request":
            s["interrupts"] += 1
            continue
        tc = _t3_item_call(seq + 1, t, ty, p)
        if tc:
            seq += 1
            s["tools"].append(tc)
    if rows:
        return
    msgs = t3.execute(
        "SELECT role, created_at, CASE WHEN json_valid(payload_json) THEN "
        "json_extract(payload_json, '$.text') END FROM orchestration_v2_projection_messages "
        "WHERE thread_id=? ORDER BY created_at, message_id", (tid,)).fetchall()
    for i, (role, at, text) in enumerate(msgs, 1):
        t = _ts(at)
        if t:
            s["times"].append(t)
        if role in ("user", "assistant") and isinstance(text, str) and text.strip():
            s["messages"].append({"seq": i, "ts": t, "role": role, "text": text})


def ingest_t3(con, home, box, h, deadline=None, known=None):
    """T3 Code's own thread store: titles/links of every thread (t3_threads) and, for providers whose transcripts we
    don't read (OpenCode, Antigravity, ...), the thread's messages as a session (agent = provider). Read-only and
    incremental (threads updated since the last pass); a T3 schema we don't know is skipped quietly. `known`: moved_in() for a
    second home, whose T3 has its own threads and its own last pass."""
    path = os.path.join(home, T3_DB)
    rep = {"threads": 0, "sessions": 0}
    if not os.path.exists(path):
        return rep
    try:
        with open(os.path.join(home, ".t3", "userdata", "environment-id")) as f:
            env = f.read().strip()
    except OSError:
        env = ""
    since_key = f"t3_since:{box}" + (f":{env}" if known is not None else "")
    row = con.execute("SELECT v FROM meta WHERE k=?", (since_key,)).fetchone()
    since = row[0] if row else ""
    was = {}      # the machine a thread's session is saved under, by its native id
    for sid, b in con.execute("SELECT id,box FROM sessions WHERE box<>?", (box,)) if known else ():
        was[sid.split(":", 2)[-1]] = b
    try:
        t3 = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as e:
        print(f"me t3: {e!r}", file=sys.stderr)
        return rep
    try:
        rows = _t3_rows(t3, since)
        for tid, title, prov, created, updated, archived, deleted, cwd, native in rows:
            if not _left(deadline):
                rep["partial"] = True
                break
            agent = T3_COVERED.get(prov) or re.sub(r"[^a-z0-9-]", "", str(prov).lower()) or "t3"
            name = native if prov in T3_COVERED and native else tid
            at = was.get(name, box)
            sid = f"{at}:{agent}:{name}"
            with con:
                if prov not in T3_COVERED and (_ts(updated) or 0) > (known or {}).get(f"t3:{tid}", ("", 0))[1]:
                    s = {"agent": agent, "session": tid, "messages": [], "tools": [], "title": title, "cwd": cwd,
                         "model": None, "interrupts": 0, "compactions": 0, "out_tokens": 0, "cache_read_tokens": 0,
                         "times": []}
                    _t3_thread_items(t3, tid, s)
                    if s["messages"] or s["tools"]:
                        store(con, at, f"t3:{tid}", summarize(s), h)
                        rep["sessions"] += 1
                con.execute("INSERT OR REPLACE INTO t3_threads VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (box, tid, prov, native, sid, h.hide(title), h.hide(cwd), _ts(created), _ts(updated), updated,
                             _ts(archived), _ts(deleted), f"t3-thread://v2/{env}/{tid}" if env else None))
                con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (since_key, updated))
            rep["threads"] += 1
    except sqlite3.Error as e:
        print(f"me t3: {e!r}", file=sys.stderr)
    finally:
        t3.close()
    return rep


def ingest(home=None, box=None, limit=None, verbose=False, budget=None, more=()):
    """Archive raw transcripts, then index new or changed ones, then T3 threads. `budget` (seconds) stops a long
    first pass early; the next pass continues where it stopped. `more`: other homes to read too (more_homes).
    Returns {"files", "parsed", "skipped", "errors", "raw", "t3", "seconds"}."""
    home = home or os.path.expanduser("~")
    box = box or socket.gethostname()
    ensure_dir(home)
    t0 = time.time()
    deadline = t0 + budget if budget else None
    rep = {"files": 0, "parsed": 0, "skipped": 0, "errors": 0}
    h = hider(home, more)
    con = connect(db_path(home))
    known = {root: moved_in(con, home, root, box) for root in (home, *more)}
    rep["raw"] = archive_raw(home, h, con, deadline, known)
    seen = {p: (sz, mt) for p, sz, mt in con.execute("SELECT path,size,mtime FROM files")}
    for root, path in ((root, path) for root in known for path in sources(root)):
        rep["files"] += 1
        try:
            st = os.stat(path)
        except OSError:
            continue
        if seen.get(path) == (st.st_size, st.st_mtime):
            rep["skipped"] += 1
            continue
        if st.st_mtime > time.time() - FRESH_S:      # still being written: next pass
            continue
        at, indexed = known[root].get(path, (box, 0))
        if st.st_mtime <= indexed:                   # another machine indexed it as it is, before it moved here
            con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (path, st.st_size, st.st_mtime, "", at))
            rep["skipped"] += 1
            continue
        if not _left(deadline):
            rep["partial"] = True
            continue
        try:
            s = parse(path)
            if not s["messages"] and not s["tools"]:
                con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (path, st.st_size, st.st_mtime, "", box))
                continue
            with con:
                sid = store(con, at, path, s, h)
                con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (path, st.st_size, st.st_mtime, sid, at))
            rep["parsed"] += 1
            if verbose:
                print(f"indexed {sid}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the rest
            rep["errors"] += 1
            print(f"me: {path}: {type(e).__name__}", file=sys.stderr)      # not its message: it could quote the text
        if limit and rep["parsed"] >= limit:
            break
    con.commit()
    rep["t3"] = ingest_t3(con, home, box, h, deadline)
    for root in more:
        for k, v in ingest_t3(con, root, box, h, deadline, known[root]).items():
            rep["t3"][k] = rep["t3"].get(k, 0) + v
    con.commit()
    con.close()
    rep["seconds"] = round(time.time() - t0, 1)
    return rep


# ---------- other boxes ----------

def _b64(b):
    return base64.b64encode(b).decode() if b else None


def _unb64(s):
    try:
        return base64.b64decode(s) if s else None
    except ValueError:
        return None


def _export_tools(con, sid):
    return [dict(r) for r in con.execute(
        "SELECT t.seq,t.ts,t.name,t.input,t.output,t.dur_s,t.is_error,b.in_len,b.out_len,b.input_z,b.output_z FROM tool_calls t "
        "LEFT JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq WHERE t.sid=? ORDER BY t.seq,t.id", (sid,))]


FULL_MAX = 8 * TOOL_FULL_MAX   # bytes a stored full input/output may unpack to


def _unpack(b):
    """A blob from another machine -> text, None when it isn't one (or unpacks to more than any machine stores)."""
    try:
        d = zlib.decompressobj()
        out = d.decompress(b, FULL_MAX)
        return None if d.unconsumed_tail else out.decode("utf-8", "replace")
    except (zlib.error, TypeError):
        return None


def _outgoing(con, h, sid):
    """One session as it leaves this machine. Hidden again on the way out, the whole session at once: rows stored before hiding
    existed leave clean too."""
    d = dict(con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
    d["messages"] = [dict(r) for r in con.execute("SELECT seq,ts,role,text FROM messages WHERE sid=? ORDER BY seq,id", (sid,))]
    d["tools"] = _export_tools(con, sid)
    for t in d["tools"]:
        t["full_in"], t["full_out"] = unz(t.pop("input_z")), unz(t.pop("output_z"))
    hide_session(h, d)
    for t in d["tools"]:
        t["input_z"], t["output_z"] = _b64(_z(t.pop("full_in"))), _b64(_z(t.pop("full_out")))
    return d


def _incoming(d):
    """Make a session from another machine what _write takes: its texts unpacked, anything that isn't text dropped."""
    d["messages"] = [m for m in d.get("messages") or [] if isinstance(m.get("text"), str)]
    d["tools"] = d.get("tools") or []
    for t in d["tools"]:
        t["full_in"], t["full_out"] = _unpack(_unb64(t.pop("input_z", None))), _unpack(_unb64(t.pop("output_z", None)))
    return d


def export_since(home, since, box=None):
    """JSON lines of this machine's sessions updated after `since` (with messages incl. thinking, tool calls and their
    full compressed input/output as base64 "input_z"/"output_z"), for `box me pull`. Opens read-write so an
    agents.db from before this version gets its new tables first."""
    with contextlib.closing(connect(db_path(home))) as con:
        con.row_factory = sqlite3.Row
        box = box or socket.gethostname()
        h = hider(home)
        ids = [i for i, in con.execute("SELECT id FROM sessions WHERE box=? AND updated>? ORDER BY updated", (box, since))]
        for sid in ids:
            yield json.dumps(_outgoing(con, h, sid), ensure_ascii=False)


SESSION_COLS = ["id", "box", "agent", "session", "parent", "path", "cwd", "title", "model", "started", "ended",
                "wall_s", "active_s", "idle_gaps", "prompts", "tool_calls", "tool_s", "errors", "interrupts",
                "compactions", "out_tokens", "cache_read_tokens", "updated"]


def import_lines(con, lines, h, skip_boxes=()):
    """Store what export_since printed on another machine (older boxes send no blobs: those sessions just lack them).
    skip_boxes: sessions that say they're from one of these are left out (a laptop's push never replaces what a
    treehouse machine indexed itself). `h` (hider(home)) hides secrets in all of it: the sender may run an older version."""
    n = 0
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or d.get("box") in skip_boxes:
            continue
        with con:
            _write(con, h, _incoming(d))
        n += 1
    return n


# A session that is still going changes all day, and is long: only the parts that changed travel (`box _me-export
# --parts`). The sender lists its updated sessions with a hash per BLOCK rows, the receiver answers with the blocks it
# doesn't have, and gets those.
BLOCK = 64


def _blocks(con, sid):
    """{"3": hash} of one session's messages and tool calls, BLOCK numbers (seq) at a time."""
    parts = {}
    for q in ("SELECT seq,ts,role,text FROM messages WHERE sid=? ORDER BY seq,id",
              "SELECT t.seq,t.ts,t.name,t.input,t.output,t.dur_s,t.is_error,b.in_len,b.out_len,b.input_z,b.output_z "
              "FROM tool_calls t LEFT JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq WHERE t.sid=? "
              "ORDER BY t.seq,t.id"):
        for r in con.execute(q, (sid,)):
            h = parts.setdefault(str(r[0] // BLOCK), hashlib.blake2b(digest_size=12))
            h.update(repr(tuple(r)).encode("utf-8", "replace"))
    return {k: h.hexdigest() for k, h in parts.items()}


def export_parts(home, since, box, inp, out):
    with contextlib.closing(connect(db_path(home))) as con:
        con.row_factory = sqlite3.Row
        # one snapshot for the hashes and the rows: an indexing pass in between can't mix two versions of a session
        con.execute("BEGIN")
        ids = [r[0] for r in con.execute("SELECT id FROM sessions WHERE box=? AND updated>? ORDER BY updated",
                                         (box or socket.gethostname(), since))]
        for sid in ids:
            out.write(json.dumps([sid, _blocks(con, sid)]) + "\n")
        out.write("\n")
        out.flush()
        want = json.loads(inp.readline() or "{}")
        h = hider(home)
        for sid in ids:
            d = _outgoing(con, h, sid) if want.get(sid) else dict(con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
            msgs, tools = d.pop("messages", []), d.pop("tools", [])
            d["title"], d["cwd"], d["path"] = h.hide(d["title"]), h.hide(d["cwd"]), h.hide(d["path"])
            d["blocks"] = {}
            for k in want.get(sid) or []:
                d["blocks"][k] = {"messages": [m for m in msgs if m["seq"] // BLOCK == int(k)],
                                  "tools": [t for t in tools if t["seq"] // BLOCK == int(k)]}
            out.write(json.dumps(d, ensure_ascii=False) + "\n")
        out.flush()


def import_parts(con, src, reply, h):
    """The receiving side of export_parts. Returns how many sessions changed; raises ValueError when the sender
    stopped early (what arrived whole is stored)."""
    want, gone, lists, listed = {}, {}, {}, False
    for line in src:
        if not line.strip():
            listed = True
            break
        sid, theirs = json.loads(line)
        # hiding can leave other text here than there, so what counts is the hash the sender gave for each part when we stored it
        mine = dict(con.execute("SELECT part, hash FROM parts WHERE sid=?", (sid,))) or _blocks(con, sid)
        lists[sid] = theirs
        want[sid] = [k for k, h in theirs.items() if mine.get(k) != h]
        gone[sid] = [k for k in mine if k not in theirs]
    if not listed:
        raise ValueError("no list of sessions")
    reply.write(json.dumps(want) + "\n")
    reply.flush()
    n = 0
    for line in src:
        d = json.loads(line)
        sid = d["id"]
        if sid not in want or set(d["blocks"]) != set(want[sid]):
            raise ValueError("not what was asked for")
        blocks = d.pop("blocks")
        d["messages"] = [m for b in blocks.values() for m in b["messages"]]
        d["tools"] = [t for b in blocks.values() for t in b["tools"]]
        with con:
            _write(con, h, _incoming(d), parts=[int(k) for k in want[sid] + gone[sid]])
            con.execute("DELETE FROM parts WHERE sid=?", (sid,))
            con.executemany("INSERT INTO parts VALUES(?,?,?)", [(sid, k, v) for k, v in lists[sid].items()])
        n += 1
    if n != len(want):
        raise ValueError("stopped early")
    return n


# Compressed, on a connection of its own: a connection shared with other commands (ControlMaster) was opened without
# compression, and ssh then ignores the option.
COMPRESSED = ("-o", "ControlPath=none", "-o", "Compression=yes")


def _pull_one(con, h, dest, since, ssh_opts):
    """Sessions stored from one machine; raises OSError or ValueError."""
    cmd = ["ssh", *ssh_opts, *COMPRESSED, dest, f"{' '.join(NICE)} box _me-export --since {since:.0f}"]
    p = subprocess.Popen([*cmd[:-1], cmd[-1] + " --parts"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True)
    try:
        n = import_parts(con, p.stdout, p.stdin, h)
    except (OSError, ValueError, KeyError, TypeError) as e:
        n = e
    for f in (p.stdout, p.stdin):      # a sender still writing or waiting stops at once
        try:
            f.close()
        except OSError:
            pass
    try:
        p.wait(30)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    if p.returncode == 2:      # an older treehouse there doesn't know --parts: whole sessions
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            with contextlib.closing(p.stdout):
                n = import_lines(con, p.stdout, h)
        finally:
            try:
                p.wait(30)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
    if p.returncode:
        raise ValueError(f"exit {p.returncode}")
    if isinstance(n, Exception):
        raise ValueError(str(n))
    return n


def pull(home, dests, ssh_opts=()):
    """Copy what each other machine indexed into this machine's agents.db. `dests` = {box: ssh destination} for this account
    (lib/sbboxcore.py projects_peers). Only sessions updated since the last pull travel."""
    con = connect(db_path(home))
    out = {}
    for name, dest in sorted(dests.items()):
        key = f"pulled:{name}"
        row = con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        since = float(row[0]) if row else 0.0
        started = time.time()
        try:
            out[name] = _pull_one(con, hider(home), dest, since, ssh_opts)
            con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(started - 60)))
            con.commit()
        except (OSError, ValueError) as e:
            out[name] = f"error ({e})"
            con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"failed:{name}", str(started)))
            con.commit()
    con.close()
    return out


def worth_asking(home, dests, every=6 * 3600):
    """The machines of `dests` the automatic pass should ask. One this account has never copied from (often it has no
    sign-in there) is tried every 6 hours, not every pass: each try is a refused sign-in in that machine's log."""
    con = connect(db_path(home))
    meta = dict(con.execute("SELECT k, v FROM meta WHERE k LIKE 'pulled:%' OR k LIKE 'failed:%'"))
    con.close()
    return {n: d for n, d in dests.items()
            if f"pulled:{n}" in meta or not 0 <= time.time() - float(meta.get(f"failed:{n}", 0)) < every}


def due(home, every=900):
    """True when the last automatic pass is older than `every` seconds (and records this one)."""
    path = db_path(home)
    if not os.path.exists(path):
        return True
    con = connect(path)
    row = con.execute("SELECT v FROM meta WHERE k='auto'").fetchone()
    now = time.time()
    if row and now - float(row[0]) < every:
        con.close()
        return False
    con.execute("INSERT OR REPLACE INTO meta VALUES('auto', ?)", (str(now),))
    con.commit()
    con.close()
    return True


KEEP_DAYS = 36500
CODEX_SUMMARY_KEY = "model_reasoning_summary"
CODEX_SUMMARY_LINE = 'model_reasoning_summary = "detailed"  # treehouse ~/me keeps readable reasoning (box help me)\n'


def _write_atomic(path, data, mode_from=None):
    tmp = path + ".sbme-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    if mode_from and os.path.exists(mode_from):
        os.chmod(tmp, os.stat(mode_from).st_mode & 0o777)
    os.replace(tmp, path)


def keep_codex_reasoning(home):
    """Codex stores its reasoning only encrypted unless reasoning summaries are on. Adds top-level
    `model_reasoning_summary = "detailed"` (Codex accepts auto|concise|detailed|none) to ~/.codex/config.toml when the
    key is absent there; never changes a value the user set, never touches a file that isn't valid TOML, and checks
    the result parses to the same settings plus that one key before replacing the file atomically. Only for
    accounts that have used Codex (~/.codex exists). Returns True when the file changed."""
    cdir = os.path.join(home, ".codex")
    if not os.path.isdir(cdir):
        return False
    path = os.path.realpath(os.path.join(cdir, "config.toml"))
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        raw = b""
    except OSError:
        return False
    try:
        text = raw.decode("utf-8")
        cur = tomllib.loads(text)
    except (UnicodeDecodeError, ValueError):
        return False
    if CODEX_SUMMARY_KEY in cur:
        return False
    new = CODEX_SUMMARY_LINE + text       # top of the file: before any [table], so it is a top-level key
    try:
        after = tomllib.loads(new)
    except ValueError:
        return False
    if after.pop(CODEX_SUMMARY_KEY, None) != "detailed" or after != cur:
        return False
    _write_atomic(path, new.encode("utf-8"), path)
    return True


def keep_history(home):
    """Agents keep their transcripts forever, with readable reasoning: Claude Code's cleanupPeriodDays (default 30
    days), T3's usage history retention and Codex's reasoning summaries. Edits only those keys, only when lower or
    absent; never rewrites a file it can't parse. Returns the list of files changed."""
    changed = []
    for rel, key, want, low in ((".claude/settings.json", "cleanupPeriodDays", KEEP_DAYS,
                                 lambda v: not isinstance(v, int) or v < KEEP_DAYS),
                                (".t3/userdata/settings.json", "usageHistoryRetentionDays", "unlimited",
                                 lambda v: v != "unlimited")):
        path = os.path.join(home, rel)
        if rel.startswith(".t3") and not os.path.exists(path):
            continue
        try:
            with open(path) as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or not low(d.get(key)):
            continue
        d[key] = want
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write_atomic(path, (json.dumps(d, indent=2) + "\n").encode(), path)
        changed.append(rel)
    try:
        if keep_codex_reasoning(home):
            changed.append(".codex/config.toml")
    except OSError as e:
        print(f"me: codex config: {e!r}", file=sys.stderr)
    return changed


# ---------- hiding secrets in what was saved before ----------
# `box me clean`. The database is written anew next to the old one from hidden text only, so no free page, index entry or log
# of the new file ever held a secret; it takes the old one's place at the very end, after every row was compared.

WORK = DB_NAME + ".clean-tmp"
_MSG = "SELECT id,seq,ts,role,text FROM messages WHERE sid=? ORDER BY id"
_TOOL = "SELECT id,seq,ts,name,input,output,dur_s,is_error FROM tool_calls WHERE sid=? ORDER BY id"
_BLOB = "SELECT seq,in_len,out_len,input_z,output_z FROM tool_blobs WHERE sid=? ORDER BY seq"


def _load(con, sid):
    """Everything stored for one session, full texts unpacked: (session row, messages, tool calls, blobs)."""
    return (con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone(), con.execute(_MSG, (sid,)).fetchall(),
            con.execute(_TOOL, (sid,)).fetchall(),
            [(q, a, b, unz(i), unz(o)) for q, a, b, i, o in con.execute(_BLOB, (sid,))])


def _hide_loaded(h, got):
    """hide_session for what _load returned."""
    row, msgs, tools, blobs = got
    ti, ci, pi = (SESSION_COLS.index(k) for k in ("title", "cwd", "path"))
    full = {b[0]: b for b in blobs}
    s = {"title": row[ti] if row else None, "cwd": row[ci] if row else None, "path": row[pi] if row else None,
         "messages": [{"text": m[4]} for m in msgs],
         "tools": [{"input": t[4], "output": t[5], "full_in": full.get(t[1], (None,) * 5)[3], "full_out": full.get(t[1], (None,) * 5)[4]}
                   for t in tools]}
    seqs = {t[1] for t in tools}
    lost = [b for b in blobs if b[0] not in seqs]            # a blob without its call: still text to hide
    s["tools"] += [{"input": None, "output": None, "full_in": b[3], "full_out": b[4]} for b in lost]
    hide_session(h, s)
    if row:
        row = tuple({ti: s["title"], ci: s["cwd"], pi: s["path"]}.get(i, v) for i, v in enumerate(row))
    out = {t[1]: x for t, x in zip(tools, s["tools"])} | {b[0]: x for b, x in zip(lost, s["tools"][len(tools):])}
    return (row, [(*m[:4], x["text"]) for m, x in zip(msgs, s["messages"])],
            [(*t[:4], x["input"], x["output"], *t[6:]) for t, x in zip(tools, s["tools"])],
            [(b[0], b[1], b[2], out[b[0]]["full_in"], out[b[0]]["full_out"]) for b in blobs])


def _drop(con, sid):
    for t, c in (("messages", "sid"), ("tool_calls", "sid"), ("tool_blobs", "sid"), ("sessions", "id")):
        con.execute(f"DELETE FROM {t} WHERE {c}=?", (sid,))


def _put(con, sid, got):
    row, msgs, tools, blobs = got
    if row:
        con.execute(f"INSERT INTO sessions VALUES({','.join('?' * len(row))})", row)
    con.executemany("INSERT INTO messages(id,sid,seq,ts,role,text) VALUES(?,?,?,?,?,?)", [(m[0], sid, *m[1:]) for m in msgs])
    con.executemany("INSERT INTO tool_calls(id,sid,seq,ts,name,input,output,dur_s,is_error) VALUES(?,?,?,?,?,?,?,?,?)",
                    [(t[0], sid, *t[1:]) for t in tools])
    con.executemany("INSERT INTO tool_blobs VALUES(?,?,?,?,?,?)", [(sid, b[0], b[1], b[2], _z(b[3]), _z(b[4])) for b in blobs])


def _changes(old, new):
    """What hiding changed in one session, [(kind, what stood there)]; ValueError when anything else differs."""
    out = []

    def same(a, b):
        if isinstance(a, str) and isinstance(b, str):
            got = sbsecrets.replaced(a, b)
            if got is None:
                raise ValueError("text changed outside a secret")
            if got and a[:1] in "{[" and a[-1:] in "}]" and _is_json(a) and not _is_json(b):
                raise ValueError("JSON broke")
            out.extend(got)
        elif a != b:
            raise ValueError("a value changed")

    if (old[0] is None) != (new[0] is None) or any(len(a) != len(b) for a, b in zip(old[1:], new[1:])):
        raise ValueError("rows are missing")
    for a, b in zip(old[0] or (), new[0] or ()):
        same(a, b)
    for olds, news in zip(old[1:], new[1:]):
        for a, b in zip(olds, news):
            for x, y in zip(a, b):
                same(x, y)
    return out


def _is_json(t):
    try:
        json.loads(t)
        return True
    except ValueError:
        return False


def _sids(con):
    """{session id: when it was last stored}; rows without a session row count too (None)."""
    out = dict(con.execute("SELECT id, updated FROM sessions"))
    for t in ("messages", "tool_calls", "tool_blobs"):
        for (sid,) in con.execute(f"SELECT DISTINCT sid FROM {t}"):
            out.setdefault(sid, None)
    return out


def _follow(live, work, h, say=None, extra=None):
    """Bring the new database up to date with the live one: write every session that is new or changed there, hidden. Each is read
    back and compared before it counts. Returns how many it wrote."""
    done = dict(work.execute("SELECT sid, updated FROM clean_done"))
    now = _sids(live)
    stale = [sid for sid, u in done.items() if sid not in now or now[sid] != u]
    with work:                 # first, so no row id is still taken
        for sid in stale:
            _drop(work, sid)
            work.execute("DELETE FROM clean_done WHERE sid=?", (sid,))
    todo = [sid for sid in now if sid not in done or done[sid] != now[sid]]
    said = time.time()
    for n, sid in enumerate(todo, 1):
        live.execute("BEGIN")            # one moment of the live file, whatever the refresh does meanwhile
        old = _load(live, sid)
        live.execute("COMMIT")
        new = _hide_loaded(h, old)
        if extra and extra.all:
            new = _again(h, new, extra)
        with work:
            _drop(work, sid)
            _put(work, sid, new)
            found = _changes(old, _load(work, sid))
            work.execute("INSERT INTO clean_done VALUES(?,?,?)", (sid, old[0][-1] if old[0] else None, len(found)))
        if say and time.time() - said > 30:
            said = time.time()
            say(f"  {n} of {len(todo)} sessions")
    return len(todo)


def _again(h, got, values):
    """Hide exact values in what _load returned (every text column)."""
    def f(v):
        return h.apply(v, h.find_values(v, values)) if isinstance(v, str) and values.maybe(v) else v
    row, *rest = got
    ti = {SESSION_COLS.index(k) for k in ("title", "cwd", "path")}
    text = ((4,), (4, 5), (3, 4))
    return (tuple(f(v) if i in ti else v for i, v in enumerate(row)) if row else None,
            *([tuple(f(v) if i in cols else v for i, v in enumerate(r)) for r in rows] for rows, cols in zip(rest, text)))


def _learn(live, work):
    """The secrets found so far (from what the markers replaced), to hide them in other sessions too. In memory only."""
    out = sbsecrets.Values()
    for (sid,) in work.execute("SELECT sid FROM clean_done WHERE found>0").fetchall():
        try:
            for kind, v in _changes(_load(live, sid), _load(work, sid)):
                if sbsecrets.teachable(kind, v) and "\\" not in v:
                    out.add(v, kind)
        except ValueError:            # changed since: _follow takes it again
            pass
    return out


def _sweep(live, work, h, values):
    """Hide what one session taught in every other one. Returns how many sessions changed."""
    n = 0
    for (sid, updated) in work.execute("SELECT sid, updated FROM clean_done").fetchall():
        got = _load(work, sid)
        new = _again(h, got, values)
        if new != got:
            old = _load(live, sid)
            if (old[0][-1] if old[0] else None) != updated:
                continue               # stored again since: _follow takes it
            with work:
                _drop(work, sid)
                _put(work, sid, new)
                work.execute("UPDATE clean_done SET found=? WHERE sid=?", (len(_changes(old, _load(work, sid))), sid))
            n += 1
    return n


def _rest(live, work, h):
    """The small tables, whole."""
    with work:
        for t in ("meta", "files", "t3_threads", "raw_files", "parts"):
            work.execute(f"DELETE FROM {t}")
            rows = live.execute(f"SELECT * FROM {t}").fetchall()
            if t == "t3_threads":
                rows = [(*r[:5], h.hide(r[5]), h.hide(r[6]), *r[7:]) for r in rows]
            if rows:
                work.executemany(f"INSERT INTO {t} VALUES({','.join('?' * len(rows[0]))})", rows)
        work.execute("INSERT OR REPLACE INTO meta VALUES('hidden', ?)", (str(sbsecrets.RULES_VERSION),))


def _compare(live, work):
    """Every row of the new database against the live one. Returns {"sessions", "messages", "tool_calls", "hidden": {kind: n}};
    ValueError when something other than secrets changed."""
    a, b = _sids(live), _sids(work)
    if a != b:
        raise ValueError("sessions differ")
    kinds = {}
    for sid in a:
        for kind, _ in _changes(_load(live, sid), _load(work, sid)):
            kinds[kind] = kinds.get(kind, 0) + 1
    out = {"sessions": len(a), "hidden": kinds}
    for t in ("messages", "tool_calls", "tool_blobs", "files", "t3_threads", "raw_files", "parts"):
        n = [c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for c in (live, work)]
        if n[0] != n[1]:
            raise ValueError(f"{t}: {n[0]} rows became {n[1]}")
        out[t] = n[0]
    work.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")       # the index says what the text says
    if work.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("the new database is damaged")
    return out


RAW_OWN = (os.path.join("claude", "projects"), os.path.join("codex", "sessions"), os.path.join("codex", "archived_sessions"))


def _own_raw(root):
    """Paths under ~/me/raw that archive_raw made: (copies, unfinished ones of a stopped pass). Only its own folders and only the names
    it gives; ~/me is the person's folder and anything else in it, raw/ included, is theirs."""
    copies, unfinished = [], []
    for own in RAW_OWN:
        for dp, _, fns in os.walk(os.path.join(root, own)):
            for f in sorted(fns):
                p = os.path.join(dp, f)
                done = f.removesuffix(".sbme-tmp").removesuffix(".clean-tmp")
                if not os.path.islink(p) and (done.endswith(".jsonl.xz") or done.endswith(".xz") and os.path.basename(dp) == "tool-results"):
                    (copies if done == f else unfinished).append(p)
    return copies, unfinished


def clean_raw(home, h, con, extra=(), say=print):
    """Hide secrets in raw copies made before hiding existed (or by older rules). Each is written next to the old one, read back,
    and takes its place with the same modification time, so the archive doesn't copy it again."""
    root = raw_dir(home)
    done = dict(con.execute("SELECT path, mtime_ns FROM raw_files WHERE rules>=?", (sbsecrets.RULES_VERSION,)))
    rep, said = {"files": 0, "changed": 0, "errors": 0}, time.time()
    copies, unfinished = _own_raw(root)
    for p in unfinished:
        if time.time() - os.stat(p).st_mtime > 3600:       # left by a pass that was stopped
            os.unlink(p)
    for p in copies:
        rel = os.path.relpath(p, root)
        try:
            st = os.stat(p)
            if done.get(rel) == st.st_mtime_ns:
                continue
            rep["files"] += 1
            tmp = p + ".clean-tmp"
            with lzma.open(p, "rb") as fi, open(tmp, "wb") as fo:
                os.chmod(tmp, 0o600)
                changed, want = hide_raw(h, fi, fo, extra)
            if changed:
                sha = hashlib.sha256()
                with lzma.open(tmp, "rb") as g:
                    while b := g.read(1 << 20):
                        sha.update(b)
                if sha.hexdigest() != want:
                    raise ValueError("read back differently")
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                if os.stat(p).st_mtime_ns != st.st_mtime_ns:       # the refresh wrote a newer, hidden copy meanwhile
                    os.unlink(tmp)
                    continue
                os.replace(tmp, p)
                rep["changed"] += 1
            else:
                os.unlink(tmp)
            con.execute("INSERT OR REPLACE INTO raw_files VALUES(?,?,?)", (rel, st.st_mtime_ns, sbsecrets.RULES_VERSION))
            con.commit()
        except Exception as e:  # noqa: BLE001 - go on with the others; its message could quote the text
            rep["errors"] += 1
            say(f"  raw/{rel}: {type(e).__name__}")
        if time.time() - said > 30:
            said = time.time()
            say(f"  {rep['files']} raw files read, {rep['changed']} had secrets")
    return rep


def _end_log(path, wait=300):
    """Fold the old database's log into it and remove it. SQLite would read a log left behind as part of the new file, and bring the
    old text back into it. Somebody searching right now holds the log open: wait for them, or stop with everything as it was."""
    end = time.time() + wait
    while True:
        old = sqlite3.connect(path, timeout=5)
        try:
            old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            gone = old.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        except sqlite3.OperationalError:
            gone = False
        finally:
            old.close()
        if gone and not any(os.path.exists(path + x) for x in ("-wal", "-journal")):
            return
        if time.time() >= end:
            raise RuntimeError("another program keeps the history open: close it and run this again")
        time.sleep(1)


def clean(home=None, swap=True, raw=True, say=print, more=()):
    """Hide secrets in everything ~/me saved before. Safe to stop and start again (it goes on where it was), and the refresh goes on
    meanwhile. With swap=False it only builds the new database, compares it and throws it away."""
    home = home or os.path.expanduser("~")
    folder, path, work_path = me_dir(home), db_path(home), os.path.join(me_dir(home), WORK)
    if not os.path.exists(path):
        return {"ok": True, "nothing": True}
    size = os.path.getsize(path)
    if shutil.disk_usage(folder).free < 4 * size:         # the new file, and two more of it while VACUUM runs; the rest is spare
        raise RuntimeError(f"not enough free disk: this needs about {4 * size / 1e9:.1f} GB for a while")
    one = open(os.path.join(folder, ".clean-lock"), "a")
    if fcntl:
        try:
            fcntl.flock(one, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            one.close()
            raise RuntimeError("it is already running")
    t0 = time.time()
    connect(path).close()                       # its tables are up to date
    h = hider(home, more)
    print_of = h.tag("clean")                     # the tag key it was started with: another one means other tags
    live = connect(path, readonly=True)
    live.isolation_level = None

    def start():
        w = sqlite3.connect(work_path, timeout=30)
        os.chmod(work_path, 0o600)
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("PRAGMA synchronous=NORMAL")
        w.execute("PRAGMA secure_delete=ON")
        w.executescript(SCHEMA + "CREATE TABLE IF NOT EXISTS clean_done(sid TEXT PRIMARY KEY, updated REAL, found INTEGER);"
                                 "CREATE TABLE IF NOT EXISTS clean_with(v TEXT);")
        return w

    def scrap():
        for ext in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(work_path + ext):
                os.unlink(work_path + ext)

    work = start()
    stamp = f"{sbsecrets.RULES_VERSION}:{print_of}"
    got = work.execute("SELECT v FROM clean_with").fetchone()
    if got and got[0] != stamp or not got and _sids(work):
        work.close()
        scrap()
        work, got = start(), None
    if not got:
        work.execute("INSERT INTO clean_with VALUES(?)", (stamp,))
        work.commit()
    try:
        say("hiding secrets in saved sessions")
        _follow(live, work, h, say)
        values = _learn(live, work)
        say(f"looking for the {len(values.all)} secrets found so far everywhere else")
        _sweep(live, work, h, values)
        rep = {"ok": True}
        if raw and swap:
            say("raw transcript copies")
            con = connect(path)
            try:
                rep["raw"] = clean_raw(home, h, con, (values,), say)
            finally:
                con.close()
        say("comparing every row with the original")
        _follow(live, work, h, None, values)
        _rest(live, work, h)
        lock = _lock(folder, exclusive=True) if swap else None        # from here on nobody else writes, for about a minute
        try:
            _follow(live, work, h, None, values)
            _rest(live, work, h)
            rep.update(_compare(live, work))
            work.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")        # nothing left of rows written twice
            work.execute("DROP TABLE clean_done")
            work.execute("DROP TABLE clean_with")
            work.commit()
            work.execute("VACUUM")
            work.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            work.execute("PRAGMA journal_mode=DELETE")
            work.close()
            live.close()
            if swap:
                _end_log(path)
                os.replace(work_path, path)
        finally:
            if lock:
                lock.close()
        rep["seconds"] = round(time.time() - t0)
        return rep
    except sqlite3.Error as e:
        raise RuntimeError(f"the database could not be read or written ({type(e).__name__})") from None
    finally:
        work.close()
        live.close()
        if not swap:
            scrap()
        one.close()


# ---------- reading ----------

def _du(path):
    total = 0
    for dp, dns, fns in os.walk(path):
        for f in fns:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def stats(home=None):
    path = db_path(home)
    if not os.path.exists(path):
        return {"exists": False}
    con = connect(path, readonly=True)
    q = lambda sql: con.execute(sql).fetchall()  # noqa: E731
    size = sum(os.path.getsize(path + ext) for ext in ("", "-wal") if os.path.exists(path + ext))
    has = {r[0] for r in q("SELECT name FROM sqlite_master WHERE type='table'")}
    out = {"exists": True, "path": path, "size_mb": round(size / 1e6, 1),
           "raw_mb": round(_du(raw_dir(home)) / 1e6, 1),
           "sessions": q("SELECT count(*) FROM sessions")[0][0],
           "messages": q("SELECT count(*) FROM messages WHERE role!='thinking'")[0][0],
           "thinking": q("SELECT count(*) FROM messages WHERE role='thinking'")[0][0],
           "tool_calls": q("SELECT count(*) FROM tool_calls")[0][0],
           "full_tool_io": q("SELECT count(*) FROM tool_blobs")[0][0] if "tool_blobs" in has else 0,
           "by_box_agent": {f"{b} {a}": n for b, a, n in q(
               "SELECT box, agent, count(*) FROM sessions GROUP BY 1,2 ORDER BY 3 DESC")},
           "first": q("SELECT datetime(min(started),'unixepoch','localtime') FROM sessions")[0][0],
           "last": q("SELECT datetime(max(started),'unixepoch','localtime') FROM sessions")[0][0]}
    con.close()
    return out


def search(home, words, limit=20, thinking=False):
    """Full-text search, newest first. Reasoning (role 'thinking') is left out unless thinking=True."""
    with contextlib.closing(connect(db_path(home), readonly=True)) as con:
        return con.execute(
            "SELECT datetime(m.ts,'unixepoch','localtime'), s.box, s.agent, m.role, coalesce(s.title,''), "
            "snippet(messages_fts, 0, '[', ']', '…', 24) FROM messages_fts JOIN messages m ON m.id=messages_fts.rowid "
            "JOIN sessions s ON s.id=m.sid WHERE messages_fts MATCH ? AND (? OR m.role!='thinking') "
            "ORDER BY m.ts DESC LIMIT ?", (words, 1 if thinking else 0, limit)).fetchall()


def sql(home, query):
    with contextlib.closing(connect(db_path(home), readonly=True)) as con:
        cur = con.execute(query)
        return [d[0] for d in cur.description or []], cur.fetchall()


def cleaned(con):
    """Whether everything saved in this history was gone over with today's rules: `clean` ran, or it began after hiding existed."""
    row = con.execute("SELECT v FROM meta WHERE k='hidden'").fetchone()
    return bool(row) and row[0].isdigit() and int(row[0]) >= sbsecrets.RULES_VERSION


def hidden(home=None):
    """Which secrets were hidden, newest first, never a value: [{"tag", "kind", "times", "sessions", "machines", "projects", "first",
    "last", "held"}]. "held": the file of this account that holds it today (so it is still in use here), or None."""
    home = home or os.path.expanduser("~")
    h = hider(home)
    held = {h.tag(v): h.where.get(v) for v in h.held.all}
    con = connect(db_path(home), readonly=True)
    info = {i: (b, c) for i, b, c in con.execute("SELECT id, box, cwd FROM sessions")}
    seen = {}
    like = "%[hidden:%"
    for q, args in (("SELECT sid, ts, text FROM messages WHERE text LIKE ?", (like,)),
                    ("SELECT id, ended, title FROM sessions WHERE title LIKE ?", (like,)),
                    ("SELECT t.sid, t.ts, t.input FROM tool_calls t LEFT JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq "
                     "WHERE b.input_z IS NULL AND t.input LIKE ?", (like,)),
                    ("SELECT t.sid, t.ts, t.output FROM tool_calls t LEFT JOIN tool_blobs b ON b.sid=t.sid AND b.seq=t.seq "
                     "WHERE b.output_z IS NULL AND t.output LIKE ?", (like,)),
                    ("SELECT t.sid, t.ts, unz(b.input_z) FROM tool_blobs b JOIN tool_calls t ON b.sid=t.sid AND b.seq=t.seq "
                     "WHERE b.input_z IS NOT NULL", ()),
                    ("SELECT t.sid, t.ts, unz(b.output_z) FROM tool_blobs b JOIN tool_calls t ON b.sid=t.sid AND b.seq=t.seq "
                     "WHERE b.output_z IS NOT NULL", ())):
        for sid, ts, text in con.execute(q, args):
            for m in sbsecrets.MARK.finditer(text or ""):
                d = seen.setdefault(m[2], {"kinds": {}, "times": 0, "sessions": set(), "machines": set(), "projects": {}, "ts": []})
                d["kinds"][m[1]] = d["kinds"].get(m[1], 0) + 1
                d["times"] += 1
                d["sessions"].add(sid)
                box, cwd = info.get(sid, (None, None))
                d["machines"].add(box or "?")
                p = os.path.basename((cwd or "").rstrip("/")) or "?"
                d["projects"][p] = d["projects"].get(p, 0) + 1
                if ts:
                    d["ts"] = [min([ts, *d["ts"][:1]]), max([ts, *d["ts"][1:]])]
    con.close()
    out = []
    for tag, d in seen.items():
        out.append({"tag": tag, "kind": min(d["kinds"], key=lambda k: (sbsecrets.RANK.get(k, 99), -d["kinds"][k])), "times": d["times"],
                    "sessions": len(d["sessions"]), "machines": sorted(d["machines"]),
                    "projects": sorted(d["projects"], key=lambda p: -d["projects"][p])[:3],
                    "first": d["ts"][0] if d["ts"] else None, "last": d["ts"][1] if d["ts"] else None,
                    "held": held[tag].replace(home, "~") if held.get(tag) else None})
    return sorted(out, key=lambda x: (x["held"] is None, -(x["last"] or 0)))


# ---------- a laptop (`box laptop setup` hands this file to the laptop's agent) ----------
# The same file runs on the person's own computer (macOS, Linux or Windows, Python 3.11+, stdlib only): ingest keeps
# that computer's agent history in its own ~/me/agents.db, and push sends what it indexed to their treehouse machines
# (`box me import` there), so `box me search` on any machine finds laptop sessions too.

def push(home, hosts, box, run=subprocess.run):
    """Send this computer's sessions updated since the last push to each host (`ssh HOST box me import`).
    Returns {host: count | "error ..."}."""
    con = connect(db_path(home))
    out = {}
    for host in hosts:
        key = f"pushed:{host}"
        row = con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        since = float(row[0]) if row else 0.0
        started = time.time()
        lines = list(export_since(home, since, box))
        if not lines:
            out[host] = 0
            continue
        try:
            r = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", *COMPRESSED, host, "box", "me", "import"],
                    input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=3600)
        except (OSError, subprocess.TimeoutExpired) as e:
            out[host] = f"error ({e})"
            continue
        if r.returncode == 0:
            con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(started - 60)))
            con.commit()
            out[host] = len(lines)
        else:
            out[host] = f"error (exit {r.returncode}: {(r.stderr or '').strip()[-200:]})"
    con.close()
    return out


def kit():
    """This file for a laptop, in one piece: sbsecrets.py goes in front as text."""
    with open(sbsecrets.__file__, encoding="utf-8") as f:
        inner = f.read()
    with open(__file__, encoding="utf-8") as f:
        mine = f.read()
    return ("import sys as _sys\nimport types as _types\n"
            f"_code = {inner!r}\n"
            '_m = _types.ModuleType("sbsecrets")\n_sys.modules["sbsecrets"] = _m\nexec(compile(_code, "sbsecrets.py", "exec"), _m.__dict__)\n'
            + mine)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="sbme.py", description="Agent history kept forever in ~/me/agents.db (treehouse).")
    s = p.add_subparsers(dest="op", required=True)
    x = s.add_parser("ingest", help="index this computer's Claude Code, Codex and T3 sessions")
    x.add_argument("--box", help="this computer's name in the history (default: its hostname)")
    x.add_argument("--budget", type=float, default=600, help="stop after this many seconds; the next run continues")
    x.add_argument("--with", dest="hosts", action="append", default=[], metavar="HOST",
                   help="a machine to agree on the tag key with, so the same secret has the same tag there")
    x = s.add_parser("push", help="send what this computer indexed to treehouse machines (ssh HOST box me import)")
    x.add_argument("hosts", nargs="+")
    x.add_argument("--box")
    x = s.add_parser("clean", help="hide passwords, keys and tokens in what was saved before hiding existed")
    x.add_argument("--check", action="store_true", help="try it on a copy, compare, change nothing")
    s.add_parser("stats")
    x = s.add_parser("search")
    x.add_argument("words", nargs="+")
    x = s.add_parser("sql")
    x.add_argument("query")
    a = p.parse_args(argv)
    home = os.path.expanduser("~")
    box = (getattr(a, "box", None) or socket.gethostname().split(".")[0]).lower()
    if a.op == "ingest":
        keep_history(home)
        ensure_dir(home)
        hosts = list(a.hosts)
        if not hosts and os.path.exists(db_path(home)):     # the machines it already sends to
            con = connect(db_path(home), readonly=True)
            hosts = [k[7:] for k, in con.execute("SELECT k FROM meta WHERE k LIKE 'pushed:%'")]
            con.close()
        agree_key(home, ssh_key_asks(hosts, ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")))
        print(json.dumps(ingest(home, box, budget=a.budget)))
    elif a.op == "push":
        print(json.dumps(push(home, a.hosts, box)))
    elif a.op == "clean":
        print(json.dumps(clean(home, swap=not a.check, say=lambda t: print(t, file=sys.stderr, flush=True))))
    elif a.op == "stats":
        print(json.dumps(stats(home), indent=2))
    elif a.op == "search":
        for r in search(home, " ".join(a.words)):
            print(f"{r[0]}  {r[1]} {r[2]} {r[3]}  {r[4][:50]}\n    {' '.join(r[5].split())}")
    elif a.op == "sql":
        cols, rows = sql(home, a.query)
        print("\t".join(cols))
        for r in rows:
            print("\t".join("" if v is None else str(v) for v in r))


if __name__ == "__main__":
    main()
