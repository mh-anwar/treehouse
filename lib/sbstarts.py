"""The ledger of starts: a task that says what it needs starts once (lib/sbplace.py place()).

Every start of such a task is written here, wherever it goes: moved, kept here, insisted on, or started here because the hook ran out of
time. The same task again, with or without its block, is first held against it. What counts as the same: the same session and text
(spaces and the block aside) or the same request id. Another model, title or machine doesn't make it another task; a line
"attempt: 2" in the block does.

What became of an earlier start is known only by
  its result in the agent's transcript, when T3 says it started
  T3's own refusal, word for word in the form T3 gives it, with a code that T3 only uses before it starts anything (refusal())
  the machine it went to, asked for the thread whose first message has this start's id
Everything else, a cut-off transcript included, is unclear, and nothing else starts until it is known. A start stays in the ledger for a
day. "attempt: 2" is always a way on.

The file is written whole, under a lock. One that can't be read is left as it is, and Damaged is raised: then nothing is moved.
Stdlib only.
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import secrets
import time

FILE_REL = os.path.join(".sharedbox", "route-starts.json")
KEEP = 86400             # both how long a start counts and how long a damaged ledger is respected
MOST = 3000              # more unsettled starts than this in a day is no ledger any more
SETTLE = 120             # a start that isn't on its machine this long after it was sent isn't on its way any more
TRIES_FOR = 1800         # a refusal counts against another try for this long
STATES = ("open", "started", "refused")
TEXTS = ("task", "request", "to", "id", "call", "state", "sub", "model")
BEFORE_ANYTHING = ("model_unavailable", "invalid_request", "target_required", "capability_denied", "runtime_mode_escalation_denied",
                   "interaction_mode_escalation_denied", "thread_credential_required")


class Damaged(Exception):
    """The ledger can't be read, or can't take another start."""


# ---------- what is the same ----------

def _hash(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20]


def task_key(session, text, bare):
    """bare: the text without its block. A task that is nothing but a block is known by the block."""
    return _hash("task", session, " ".join((bare if bare.strip() else text).split()))


def request_key(session, rid):
    return _hash("request", session, str(rid)) if rid else ""


def matching(rows, tasks, request, attempt):
    """The starts of the same work, oldest first. attempt None: a task without a block, which may be any of them."""
    return sorted((e for e in rows if attempt in (None, e["attempt"]) and (e["task"] in tasks or request and e["request"] == request)),
                  key=lambda e: e["ts"])


def new_id():
    return "th-" + secrets.token_hex(8)


def note(sid):
    return f"\n\n(treehouse start id: {sid})"


def refusal(text):
    """"model" or "refused" when this is T3 saying that it started nothing, else ""."""
    try:
        d = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return ""
    if not isinstance(d, dict) or d.get("_tag") != "OrchestratorMcpFailure" or d.get("code") not in BEFORE_ANYTHING:
        return ""
    return "model" if d["code"] == "model_unavailable" else "refused"


def result(block):
    """What a tool result in the transcript proves: "started", "model", "refused", or "" for nothing."""
    if not isinstance(block, dict):
        return ""
    if block.get("is_error") in (None, False):
        return "started"
    c = block.get("content")
    if isinstance(c, list) and len(c) == 1 and isinstance(c[0], dict):
        c = c[0].get("text")
    return refusal(c)


# ---------- the file ----------

def _alive(e, now):
    return abs(now - e["ts"]) < KEEP


def _good(e):
    return isinstance(e, dict) and all(isinstance(e.get(k), str) and len(e[k]) <= 300 for k in TEXTS) and e["state"] in STATES \
        and type(e.get("ts")) in (int, float) and math.isfinite(e["ts"]) and type(e.get("attempt")) is int and type(e.get("marked")) is bool


class Ledger:
    def __init__(self, home):
        self.path = os.path.join(home, FILE_REL)

    def _load(self):
        try:
            with open(self.path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return []
        except OSError as ex:
            raise Damaged(str(ex)) from None
        try:
            d = json.loads(raw)
            rows = d["starts"] if d["v"] == 1 else None
        except (ValueError, KeyError, TypeError, RecursionError):
            rows = None
        if not isinstance(rows, list) or not all(map(_good, rows)):
            with contextlib.suppress(OSError):
                if time.time() - os.stat(self.path).st_mtime > KEEP:      # whatever it held no longer counts
                    os.replace(self.path, self.path + ".damaged")
                    return []
            raise Damaged("not readable")
        return rows

    def read(self, now):
        return [e for e in self._load() if _alive(e, now)]

    def change(self, now, fn, wait=None):
        """fn(rows) under the lock, then the rows as it left them are kept. wait: seconds for the lock (None: as long as it takes)."""
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as ex:
            raise Damaged(str(ex)) from None
        try:
            end = None if wait is None else time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | (0 if end is None else fcntl.LOCK_NB))
                    break
                except OSError as ex:
                    if ex.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= end:
                        raise Damaged("busy") from None
                    time.sleep(0.01)
            rows = [e for e in self._load() if _alive(e, now)]
            before = json.dumps(rows)
            got = fn(rows)
            if json.dumps(rows) != before:
                self._save(rows)
            return got
        finally:
            os.close(fd)

    def _save(self, rows):
        for state in ("refused", "started"):       # what is settled goes first, what isn't never does
            while len(rows) > MOST and (old := next((e for e in rows if e["state"] == state), None)):
                rows.remove(old)
        if len(rows) > MOST:
            raise Damaged("full")
        tmp = f"{self.path}.tmp-{os.getpid()}"
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"v": 1, "starts": rows}, f)
            os.replace(tmp, self.path)
        except OSError as ex:
            raise Damaged(str(ex)) from None


# ---------- what became of it ----------

def settle(rows, request, now, ended, ask):
    """What became of the earlier starts of this work: {"seen": ids that are settled, "refused": rows that certainly didn't start,
    lately and since the last that did, "marks": {id: state}, "held": (why, text) when nothing may start now}.
    ended(row): result() of its call. ask(row): the thread it became on its machine, "" for none, None when that can't be told."""
    out = {"seen": set(), "refused": [], "marks": {}, "held": None}
    on = max((e["attempt"] for e in rows), default=1) + 1
    more = f"To start it once more on purpose, put a treehouse-needs block with the line \"attempt: {on}\" in the task."
    for e in rows:
        where = e["to"] or "another machine"
        end = e["state"] if e["state"] != "open" else ended(e)
        if end == "started":
            out["marks"][e["id"]] = "started"
            if request and e["request"] == request:
                out["held"] = (f"that request already started on {where}",
                               f"treehouse: this request already started on {where}. Follow the task or thread of the first call. {more}")
                return out
            out["seen"].add(e["id"])
            out["refused"] = []
            continue
        if end not in ("refused", "model"):
            thread = ask(e) if e["marked"] and e["to"] else None
            if thread:
                out["held"] = (f"the first request did start on {where}",
                               f"treehouse: the first call did start, on {where}: T3 thread {thread} there. Follow that one. {more}")
                return out
            if thread is None or now - e["ts"] < SETTLE:
                out["held"] = (f"it isn't clear if the first request started on {where}",
                               f"treehouse: it isn't clear if the first call started on {where}, so nothing else starts now. " + (
                                   "That can't be found out from here at the moment: look in T3 for its thread. " if thread is None else
                                   "Make the same call again in two minutes. ") + more)
                return out
        out["seen"].add(e["id"])
        out["marks"][e["id"]] = "refused"
        if now - e["ts"] < TRIES_FOR:
            out["refused"].append({**e, "how": end, "new": e["state"] == "open"})
    return out


def mark(rows, marks):
    for e in rows:
        if e["id"] in marks:
            e["state"] = marks[e["id"]]


def add(rows, tasks, request, attempt, seen, row):
    """Write a start down, unless one that nobody looked at yet is there: then somebody else was first. Returns whether it may start."""
    if any(e["id"] not in seen and e["state"] != "refused" for e in matching(rows, tasks, request, attempt)):
        return False
    rows.append(row)
    return True
