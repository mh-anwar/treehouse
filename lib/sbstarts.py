"""The ledger of starts: a call that carries a request id, or says what its task needs, starts once (lib/sbplace.py place()).

A call with an id and no block that stays on one machine is T3's own matter: T3 answers a repeated id with the first result. So its text is left
alone, a repeat goes to the same T3 unchanged (only_here), and trouble with the ledger stops it only when something says that the id was
moved (lib/sbplace.py may_run_here). For all other tracked work there is one way to a start: add(), under the lock, as the last thing before the hook answers. Without it nothing starts: a hook that
runs out of time or can't trust the ledger refuses the call. The same work is the same session with the same request id, or with the same
text (spaces and the block aside) when one of the two has a block. Another model, title or machine doesn't make it other work. A higher
"attempt: 2" in the block does, and the attempts of one piece of work only go up: a call without a block belongs to the last one.

What became of an earlier start is known only by
  its result in the agent's transcript, when T3 says it started
  T3's own refusal, word for word in the form T3 gives it, with a code that T3 only uses before it starts anything (refusal())
  the machine it went to, asked for the thread whose first message has this start's id
Everything else, a cut-off transcript included, is unclear, and nothing else starts until it is known. A start stays in the ledger for a
day. There is always a way on, and every refusal says it: a higher attempt, or a call with neither id nor block, which is never tracked.

The file is written whole, under a lock. One that can't be read is left as it is, and Damaged is raised.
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
MOST = 10000             # more unsettled starts than this in a day is no ledger any more
SETTLE = 120             # a start that isn't on its machine this long after it was sent isn't on its way any more
TRIES_FOR = 1800         # a refusal counts against another try for this long
STATES = ("open", "started", "refused")
TEXTS = ("task", "request", "to", "id", "call", "state", "sub", "model")
BEFORE_ANYTHING = ("model_unavailable", "invalid_request", "target_required", "capability_denied", "runtime_mode_escalation_denied",
                   "interaction_mode_escalation_denied", "thread_credential_required")


PLAIN = ("Look in T3 for its thread. If it isn't running, make the call without clientRequestId and without a treehouse-needs block: then it "
         "starts like any other.")
NO_TIME = ("there was no time to make sure that it runs only once",
           f"treehouse: there was no time to make sure that this runs only once, so nothing was started. Make the same call again. {PLAIN}")
NO_LEDGER = ("what started before can't be read",
             f"treehouse: the record of earlier starts can't be read, so it isn't known if this already runs, and nothing was started. {PLAIN}")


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


def same(rows, work):
    """Every start of this work, oldest first. work: {"tasks", "request", "attempt" (None without a block), "block"}."""
    return sorted((e for e in rows if work["request"] and e["request"] == work["request"]
                   or e["task"] in work["tasks"] and (work["block"] or e["block"])), key=lambda e: e["ts"])


def against(rows, work):
    """Those that stand in its way: not the ones before a higher attempt."""
    return [e for e in same(rows, work) if e["attempt"] >= (work["attempt"] or 0)]


def only_here(rows, work, here):
    """The first start of this request id when all that count went to this machine's T3 and none had a block, else None."""
    live = [e for e in against(rows, work) if e["state"] != "refused"]
    return live[0] if live and work["request"] and not work["block"] and all(
        e["to"] == here and e["request"] == work["request"] and not e["block"] for e in live) else None


def noted(work, now, here, known):
    """A start that could only be noted in the state file, as a row of the ledger, or None. known(key): whether that request or task is noted."""
    request, task = work["request"] if work["request"] and known(work["request"]) else "", next(filter(known, work["tasks"]), "")
    return {"task": task, "request": request, "attempt": 1, "block": False, "to": here, "id": "noted", "ts": now, "state": "open", "call": "",
            "marked": False, "sub": "", "model": ""} if request or task else None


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
        and type(e.get("ts")) in (int, float) and math.isfinite(e["ts"]) and type(e.get("attempt")) is int \
        and type(e.get("marked")) is bool and type(e.get("block")) is bool \
        and isinstance(e.get("routed", ""), str)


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

def way_on(rows, work):
    on = max((e["attempt"] for e in same(rows, work)), default=1) + 1
    return (f"To start it once more on purpose, put a treehouse-needs block with the line \"attempt: {on}\" in the task"
            + (", and give the call another clientRequestId." if work["request"] else "."))


def settle(rows, work, now, ended, ask):
    """What became of the earlier starts of this work: {"seen": ids that are settled, "refused": rows that certainly didn't start,
    lately and since the last that did, "marks": {id: state}, "held": (why, text) when nothing may start now}. rows: the whole ledger.
    ended(row): result() of its call. ask(row): the thread it became on its machine, "" for none, None when that can't be told."""
    out = {"seen": set(), "refused": [], "marks": {}, "held": None}
    more, request = way_on(rows, work), work["request"]
    for e in against(rows, work):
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


def add(rows, work, settled, start, last_look=lambda: None):
    """Reserve one start, under the lock: "" when it may go ahead, else the text that refuses it. settled: settle()'s answer; a start it
    didn't see is another call's, which was first. start: "to", "id", "ts", "call", "marked", "sub", "model". last_look(): a start noted only in the state file, or None."""
    for e in rows:
        e["state"] = settled["marks"].get(e["id"], e["state"])
    def first(found):
        return any(e["id"] not in settled["seen"] and e["state"] != "refused" for e in against(found, work))
    if first(rows) or (row := last_look()) and first([row]):
        return f"treehouse: the same work was started a moment ago by another call. Follow that one. {way_on(rows, work)}"
    before = same(rows, work)       # the attempt only goes up, and work that had a block is still known by its text without one
    rows.append({**start, "task": work["tasks"][0] if work["tasks"] else "", "request": work["request"], "state": "open",
                 "block": work["block"] or any(e["block"] for e in before), "attempt": max([work["attempt"] or 1, *(e["attempt"] for e in before)])})
    return ""
