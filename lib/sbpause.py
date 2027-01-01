"""Work that waits for a usage limit: which allowance is used up, what restarts by itself, what never started (docs/router.md).

  box paused [--json]        what waits, until when, and what restarts by itself
  box paused cancel ID       that restart doesn't happen (the delegate's whole thread or task id)

What T3 does (0.1.18, from outside there is no way to change it):
  * With its setting for limited threads on, or when somebody asked for it in one thread, T3 notes a restart in the thread
    (limitRecovery: runId, resetAt, autoResume, requestId) and sends "Continue where you left off." after the reset. A settled
    or archived thread is left out, and settling switches a noted restart off. That is the only way T3's command line offers.
  * task_cancel switches it off too, but not in older versions. A delegate on another machine is noted in that machine's T3.
  * It holds new delegates of a sign-in that hit a limit: their run stays at "starting" without a start time. A pool of accounts
    behind one sign-in is one sign-in to T3.

Rules here. A wrong call-off is far worse than a missed one:
  * Two things are proof: the parent's own task_cancel of exactly this delegate, after it stopped, and hand_over() for exactly
    this run. Everything else that looks like it (the same task text, an archived parent) is shown, never acted on.
  * An action belongs to the run and the restart request it was decided for. Both are read again right before it. The command
    line can't make that one step, so they are read once more after it: if something else came in between, that is reported and
    left alone, because what somebody wants there can't be known.
  * Settling is the only thing done to T3. Nothing here starts work or goes on with it: T3 does, or a message in the thread.
  * A limit belongs to the account it happened on. When a sign-in changes hands, what was known about it ends.
  * "Couldn't look" (Unavailable) is never "nothing there". T3's database is only read. No model is called to find out.
Stdlib only.
"""

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time

import sbbalance
import sbroutermoves
import sbrouterusage

STATE_REL = os.path.join(".sharedbox", "pauses.json")      # see store()
LOOK_BACK = 8 * 86400      # a weekly limit, and a day
FRESH = 30                 # what T3's database said this long ago will do for the placement hook
NO_TIME = sbroutermoves.NO_RESET_S
HELD_AFTER = 120           # "starting" for less than this is an ordinary start
OVERDUE = 86400            # T3 plans no restart for a limit that reset longer ago than this
KEEP = 9 * 86400           # last words about a delegate, longer than one is looked at
ASK_AGAIN = 3600           # a machine that found no restart is asked again after this
FURTHEST = 60 * 86400      # no allowance resets later than this: a nonsense time from another machine
PASS_TIME = 90             # one pass; what is left waits for the next
CANCEL_TOOLS = ("mcp__t3-code__task_cancel", "t3-code.task_cancel")       # Claude's name for it, and Codex's
BY_T3 = "limit-arm:"       # how the id of a restart request starts that T3 made by itself
LAST_WORD = ("off", "started", "asked-for", "conflict")      # what another machine isn't asked about again
LIMIT_TEXT = re.compile(r"limit|quota|\b429\b|cooling down|out of usage", re.I)


class Unavailable(Exception):
    """T3's records can't be read now (locked, damaged, another version). Never the same as an empty answer."""


def _ts(v):
    """Seconds with their fraction: a cancellation half a second before the failure isn't one after it."""
    part = re.match(r".{19}(\.\d+)", v) if isinstance(v, str) else None
    whole = sbroutermoves._iso_ts(v)
    return whole + float(part[1]) if whole and part else whole


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t))


def _js(text):
    try:
        d = json.loads(text) if text else {}
    except (ValueError, TypeError):
        d = {}
    return d if isinstance(d, dict) else {}


def _sub(d, key):
    return d[key] if isinstance(d.get(key), dict) else {}


def clean(text, n=80):
    """Titles and names come from anywhere: one line, no control characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())[:n]


def clock(t, now):
    """05:30, or Thu 05:30 on another day (this machine's time, which `date` shows too)."""
    same = time.localtime(t)[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same else "%a %H:%M", time.localtime(t))


# ---------- the account's private state ----------

SHOWN = ("thread", "run", "task", "parent", "title", "instance", "model")


def store(home):
    """{"ts", "pauses", "worked": {sign-in: {model: when}}, "accounts": {sign-in: {"id", "since", "changed"}}, "handed": {thread:run:
    {...}}, "work": {thread:run: {"state", "ts", ...}}}, changed under a lock. A damaged file is put aside, not written over."""
    path = os.path.join(home, STATE_REL)
    inner = sbbalance.locked_store(path)

    def change(fn):
        def go(s):
            if not s and os.path.exists(path) and os.path.getsize(path) > 2:
                os.replace(path, path + ".damaged")
            for k in ("work", "handed", "worked", "accounts"):
                if not isinstance(s.get(k), dict):
                    s[k] = {}
            return fn(s)
        return inner(go)
    return change


def read_state(home):
    try:
        with open(os.path.join(home, STATE_REL)) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s = s if isinstance(s, dict) else {}
    return {**s, **{k: {a: b for a, b in _sub(s, k).items() if isinstance(b, dict)} for k in ("work", "handed", "worked", "accounts")}}


def _key(w):
    return f"{w['thread']}:{w['run']}"


def _put(home, w, state, now, **kw):
    """Keep the last word about one piece of work."""
    store(home)(lambda s: s["work"].__setitem__(_key(w), {**(s["work"].get(_key(w)) or {}), **{k: w[k] for k in SHOWN if k in w},
                                                          "state": state, "ts": now, **kw}))


# ---------- which allowance ----------

def _hash(kind, text):
    return hashlib.sha256(f"treehouse {kind} {text}".encode()).hexdigest()[:16]


def allowance(home, instance, insts=None):
    """An id for the account behind a sign-in, the same on every machine that uses it, or "" when it isn't known. A short
    hash: other machines may see it, and it says no address, account or sign-in."""
    info = (insts if insts is not None else sbrouterusage.provider_instances(home)).get(instance) or {}
    raw = ""
    try:
        if info.get("billing") == "proxy":
            with open(os.path.join(sbrouterusage.t3_base(home), "settings.json")) as f:
                inst = (json.load(f).get("providerInstances") or {}).get(instance) or {}
            raw = next((str(e.get("value")) for e in inst.get("environment") or []
                        if e.get("name") in sbrouterusage.PROXY_URL_VARS and e.get("value")), "")
            if re.search(r"//(?:localhost|127\.|\[::1\])", raw):
                raw = ""      # each machine's own: the same address, not the same accounts
        elif info.get("driver") == "codex":
            with open(os.path.join(info.get("home_path") or os.path.join(home, ".codex"), "auth.json")) as f:
                raw = (json.load(f).get("tokens") or {}).get("account_id")
        elif info.get("driver") == "claudeAgent":
            if "CLAUDE_CODE_OAUTH_TOKEN" in info.get("env_names", ()) or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
                return ""  # an overriding token need not belong to the account on disk
            own, shared = info.get("home_path"), os.path.join(home, ".config", "treehouse", "claude-token")
            if not own and os.path.exists(shared):
                with open(shared) as f:
                    raw = f.read(4096).strip()
            else:
                with open(os.path.join(own or home, ".claude.json")) as f:
                    raw = (json.load(f).get("oauthAccount") or {}).get("accountUuid")
    except (OSError, ValueError, AttributeError):
        raw = ""
    return _hash(f"allowance {info.get('driver')}", raw) if isinstance(raw, str) and raw.strip() else ""


# ---------- reading T3 (read-only) ----------

def _said_cancelled(out, task):
    """Whether this is T3's answer to a task_cancel of `task` (it says "failed" for one that had already failed)."""
    if isinstance(out, str):
        try:
            return _said_cancelled(json.loads(out), task)
        except ValueError:
            return False
    if isinstance(out, list):
        return any(_said_cancelled(x, task) for x in out)
    if not isinstance(out, dict):
        return False
    if isinstance(out.get("status"), str) and out.get("taskId") == task and "code" not in out:
        return True
    return any(_said_cancelled(out.get(k), task) for k in ("content", "text", "structuredContent", "result"))


class Look:
    """One consistent look at T3's database and the account's usage readings; everything below works on it, so a pass reads
    each table once. thread: only this one (and its parent), for the check right before and after an action. Raises
    Unavailable; an account without T3 is simply empty (`there` is False)."""

    def __init__(self, home, now, thread=""):
        self.home, self.now, self.only, self.there = home, now, thread, False
        self.runs, self.threads, self.limits, self.subs, self.cancels, self.questions, self.newest, self.queued = {}, {}, {}, {}, {}, set(), {}, set()
        self.insts = sbrouterusage.provider_instances(home)
        self.usage = sbrouterusage.read_state(home).get("subs") or {}
        self.state = read_state(home)
        self.accounts = dict(self.state["accounts"])
        for sid in self.insts:
            mine, old = allowance(home, sid, self.insts), self.accounts.get(sid) or {}
            if mine and mine != old.get("id"):
                self.accounts[sid] = {"id": mine, "since": now, "changed": bool(old)}
        self.moved = {e.get("key") for e in sbroutermoves.read_journal(home) if e.get("state") == "done" and e.get("new_thread_id")}
        try:
            with open(os.path.join(sbrouterusage.t3_base(home), "settings.json")) as f:
                self.auto = json.load(f).get("autoResumeLimitedThreads") is True
        except (OSError, ValueError, AttributeError):
            self.auto = False
        path = sbroutermoves.db_path(home)
        if not os.path.exists(path):
            return
        try:
            con = sbroutermoves._open_ro(path)
            try:
                con.execute("BEGIN")
                version = con.execute("SELECT MAX(migration_id) FROM effect_sql_migrations").fetchone()[0]
                if int(version or 0) < sbroutermoves.MIN_MIGRATION_ID:
                    raise Unavailable("another version of T3")
                self._read(con)
            finally:
                con.close()
        except (sqlite3.Error, ValueError, TypeError, OSError) as ex:
            raise Unavailable(type(ex).__name__) from ex
        self.there = True

    def _in(self, con, sql, ids):
        ids = sorted(i for i in ids if i)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            yield from con.execute(sql.replace("(?)", "(" + ", ".join("?" * len(part)) + ")"), part)

    def _limit_items(self, con, failed):
        # Match both keys before inspecting JSON. This also works with a thread-first index.
        # No failures means no query. Keep each batch below older SQLite's 999 parameters.
        keys = [(r["thread"], rid) for rid, r in failed.items()]
        for i in range(0, len(keys), 400):
            part = keys[i:i + 400]
            values = ", ".join(["(?, ?)"] * len(part))
            yield from con.execute(
                "SELECT run_id, payload_json FROM orchestration_v2_projection_turn_items "
                f"WHERE (thread_id, run_id) IN (VALUES {values}) AND type = 'error' AND status = 'failed' "
                "AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END",
                [v for key in part for v in key])

    def _read(self, con):
        cut = _iso(self.now - LOOK_BACK)
        where, args = ("r.thread_id = ?", (self.only,)) if self.only else \
            ("(r.requested_at > ? OR r.completed_at > ? OR r.completed_at IS NULL)", (cut, cut))
        last = {}
        for rid, tid, n, status, asked, done, inst, pj in con.execute(
                "SELECT r.run_id, r.thread_id, r.ordinal, r.status, r.requested_at, r.completed_at, r.provider_instance_id, r.payload_json "
                f"FROM orchestration_v2_projection_runs r WHERE {where}", args):
            p = _js(pj)
            r = {"run": rid, "thread": tid, "n": n or 0, "status": status, "asked": _ts(asked), "done": _ts(done), "started": p.get("startedAt"),
                 "instance": str(inst or p.get("providerInstanceId") or ""), "model": str(_sub(p, "modelSelection").get("model") or ""),
                 "again_of": p.get("usageLimitContinuationOfRunId") or "", "task": p.get("delegatedTaskId") or "",
                 "by": str(p.get("userMessageId") or ""), "root": p.get("rootNodeId")}
            self.runs[rid] = r
            # T3's own rule for the latest executed run: the one that ended last; waiting turns, and cancelled ones that never
            # started, don't count.
            if status in ("queued", "held"):
                self.queued.add(tid)
            elif not (status == "cancelled" and not r["started"]):
                order = (not r["done"], r["done"], r["n"], rid)
                if tid not in last or order > last[tid]:
                    last[tid], self.newest[tid] = order, r
        failed = {r["run"]: r for r in self.runs.values() if r["status"] == "failed" and (self.only or max(r["done"], r["asked"]) > self.now - LOOK_BACK)}
        for rid, pj in self._limit_items(con, failed):
            item = _js(pj)
            if rid in failed and (not item.get("nodeId") or not failed[rid]["root"] or item["nodeId"] == failed[rid]["root"]):   # not a subagent's
                f, r = _sub(item, "failure"), failed[rid]
                self.limits[rid] = {**r, "at": r["done"] or r["asked"], "reset": _ts(f.get("resetAt")), "message": str(f.get("message") or "")}
        self._threads(con, {r["thread"] for r in self.runs.values()} | {self.only})
        kids = {t for t, r in self.newest.items() if self._is_delegate(t) and (r["run"] in self.limits or r["status"] != "completed")}
        for row in self._in(con, "SELECT subagent_id, thread_id, child_thread_id, status, completed_at, updated_at, payload_json "
                                 "FROM orchestration_v2_projection_subagents WHERE child_thread_id IN (?)", kids):
            self._add_sub(row)
        cond, args = (" AND thread_id = ?", (self.only,)) if self.only else (" AND updated_at > ?", (cut,))
        for row in con.execute("SELECT subagent_id, thread_id, child_thread_id, status, completed_at, updated_at, payload_json FROM "
                               "orchestration_v2_projection_subagents WHERE origin = 'app_owned' AND child_thread_id IS NULL "
                               "AND status IN ('failed', 'cancelled')" + cond, args):
            self._add_sub(row)
        ups = {s["parent"] for s in self.subs.values()} | {self._up(t) for t in kids}
        self._threads(con, ups - set(self.threads))
        for row in self._in(con, "SELECT subagent_id, thread_id, child_thread_id, status, completed_at, updated_at, payload_json "
                                 "FROM orchestration_v2_projection_subagents WHERE origin = 'app_owned' AND thread_id IN (?)", ups):
            self._add_sub(row)
        for tid, pj in self._in(con, "SELECT thread_id, payload_json FROM orchestration_v2_projection_turn_items WHERE type = 'dynamic_tool' "
                                     "AND status = 'completed' AND instr(payload_json, 'task_cancel') > 0 AND thread_id IN (?)", ups):
            p = _js(pj)
            task, at = _sub(p, "input").get("taskId"), _ts(p.get("startedAt"))
            if p.get("toolName") in CANCEL_TOOLS and task and at and _said_cancelled(p.get("output"), task):
                self.cancels[(tid, task)] = max(at, self.cancels.get((tid, task), 0))
        self.questions = {t for (t,) in self._in(con, "SELECT thread_id FROM orchestration_v2_projection_runtime_requests WHERE resolved_at IS NULL "
                                                      "AND status NOT IN ('resolved', 'completed', 'cancelled', 'expired') AND thread_id IN (?)", kids)}

    def _threads(self, con, ids):
        for tid, arch, gone, pj in self._in(con, "SELECT thread_id, archived_at, deleted_at, payload_json FROM "
                                                 "orchestration_v2_projection_threads WHERE thread_id IN (?)", ids):
            t = _js(pj)
            self.threads[tid] = {**t, "gone": bool(arch or gone), "settled": t.get("settledOverride") == "settled" or bool(t.get("settledAt"))}

    def _add_sub(self, row):
        task, parent, child, status, done, seen, pj = row
        p = _js(pj)
        self.subs[task] = {"task": task, "parent": parent or "", "child": child or "", "status": status, "done": _ts(done) or _ts(seen), "at": _ts(p.get("startedAt")),
                           "title": clean(p.get("title")), "prompt": str(p.get("prompt") or ""), "result": str(p.get("result") or ""), "far": _sub(p, "remoteChild"),
                           "instance": str(p.get("providerInstanceId") or ""), "model": str(p.get("model") or "")}

    def _is_delegate(self, tid):
        t = self.threads.get(tid) or {}
        return _sub(t, "lineage").get("relationshipToParent") == "subagent" or bool(_sub(t, "delegatedFrom"))

    def _up(self, tid):
        t = self.threads.get(tid) or {}
        return str(_sub(t, "delegatedFrom").get("threadId") or _sub(t, "lineage").get("parentThreadId") or "")

    def _work(self, r):
        """A delegate by its newest run `r`. "chain": the runs that T3's own restarts tie together, newest first; "since": when
        that work stopped first; "pure": every restart in it was T3's own idea; "tasks": every task id it had."""
        t = self.threads[r["thread"]]
        chain, since, pure = [r["run"]], r["done"] or r["asked"], True
        cur = r
        while cur["again_of"]:
            before = self.runs.get(cur["again_of"])
            if not before or before["run"] in chain:
                pure = False
                break
            # Somebody pressed "resume" here: what was cancelled before that doesn't count any more.
            pure = pure and cur["by"].startswith("limit-resume:") and BY_T3 in cur["by"]
            chain.append(before["run"])
            if pure:
                since = before["done"] or before["asked"]
            cur = before
        rows = sorted((s for s in self.subs.values() if s["child"] == r["thread"]), key=lambda s: s["at"])
        other = {x["task"] for x in self.runs.values() if x["thread"] == r["thread"] and x["run"] not in chain and x["task"]}
        named = {self.runs[x]["task"] for x in chain if self.runs[x]["task"]}
        tasks = named | {s["task"] for s in rows if s["task"] not in other}
        task = r["task"] or (rows[-1]["task"] if rows else "")
        parent = next((s["parent"] for s in reversed(rows)), "") or self._up(r["thread"])
        lr, sel = _sub(t, "limitRecovery"), _sub(t, "modelSelection")
        on = str(t.get("providerInstanceId") or sel.get("instanceId") or r["instance"])
        return {"thread": r["thread"], "run": r["run"], "task": task, "tasks": sorted(tasks), "chain": chain,
                # a run that somebody's message started isn't what the thread's first task asked for
                "of_task": sorted(named or (tasks if self.runs[chain[-1]]["n"] == 1 else ())), "since": since, "pure": pure,
                "parent": parent, "title": clean(t.get("title")), "instance": r["instance"], "model": clean(r["model"]), "now_on": on, "queued": r["thread"] in self.queued, "asked": r["asked"], "done": r["done"],
                "started": r["started"], "status": r["status"], "closed": t["gone"] or t["settled"], "question": r["thread"] in self.questions,
                "reopened": t.get("settledOverride") == "active", "snooze": _ts(t.get("snoozedUntil")), "recovery": lr, "request": self.request(r["thread"])}

    def request(self, tid):
        """The id of the restart request for this thread's newest run, "" without one."""
        lr = _sub(self.threads.get(tid) or {}, "limitRecovery")
        return str(lr.get("requestId") or "") if lr.get("runId") and lr.get("runId") == (self.newest.get(tid) or {}).get("run") else ""

    def stopped(self):
        """Delegates whose newest run ended on a usage limit and that are still open. "plan": when T3 restarts it, 0 when it
        doesn't; "by_itself": T3 surely planned that alone (its request says so, and nobody reopened the thread). "moved": the
        thread uses another provider now, and T3 restarts a run only on the one it failed on."""
        out = []
        for tid, r in sorted(self.newest.items()):
            x = self.limits.get(r["run"])
            if not x or not self._is_delegate(tid):
                continue
            w = self._work(r)
            if w["closed"]:
                continue
            up, lr = self.threads.get(w["parent"]) or {}, w["recovery"]
            noted = lr.get("runId") == r["run"]
            will = lr.get("autoResume") is True if noted else self.auto and x["reset"] > self.now - OVERDUE and not up.get("gone") and not up.get("settled")
            moved = w["now_on"] != w["instance"]
            will = will and not moved and _sub(self.threads[tid], "handoff").get("state") != "departed"
            reset = _ts(lr.get("resetAt")) if noted else x["reset"]
            out.append({**w, "moved": moved, "reset": reset, "plan": max(reset, w["snooze"]) if will and reset else 0,
                        "by_itself": noted and w["request"].startswith(BY_T3) and not w["reopened"]})
        return out

    def far(self):
        """Delegates of this machine's threads that ended on another one, perhaps on a limit: T3 there would restart them."""
        out = []
        for s in sorted(self.subs.values(), key=lambda s: s["task"]):
            far = s["far"]
            if s["child"] or not far.get("threadId") or s["status"] not in ("failed", "cancelled") or s["result"] and not LIMIT_TEXT.search(s["result"]) \
                    or s["status"] == "cancelled" and far.get("stoppedThere") is True:
                continue
            run = str(far.get("runId") or "")
            out.append({"thread": str(far["threadId"]), "run": run, "task": s["task"], "tasks": [s["task"]], "chain": [run], "since": s["done"], "parent": s["parent"],
                        "title": s["title"], "env": str(far.get("environmentId") or ""), "instance": s["instance"], "model": clean(s["model"])})
        return out

    def _from(self, instance):
        """What is older than this about a sign-in happened on another account. 0: it didn't change since treehouse knows it."""
        a = self.accounts.get(instance) or {}
        return float(a.get("since") or 0) if a.get("changed") else 0

    def worked(self):
        """{sign-in: {model: when the newest turn that finished was asked for}}"""
        out = {}
        for r in self.runs.values():
            if r["status"] == "completed" and r["asked"] >= self._from(r["instance"]):
                m = out.setdefault(r["instance"], {})
                m[r["model"].lower()] = max(r["asked"], m.get(r["model"].lower(), 0))
        return out

    def reading(self, instance, since):
        """What the provider's own usage reading said after `since`: ("free" | "used" | "", until, when it was read)."""
        sub = self.usage.get(instance) if isinstance(self.usage.get(instance), dict) else {}
        wins = []
        for w in sub.get("windows") or ():
            try:
                row = (float(w["left"]), float(w.get("resets_at") or 0), float(w.get("read_at") or 0))
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if max(since, self._from(instance)) < row[2] <= self.now + 60:
                wins.append(row)
        empty = [w for w in wins if w[0] <= 0 and w[1] > self.now]
        if empty:
            return ("used", max(w[1] for w in empty), max(w[2] for w in empty))
        return ("free", 0, min(w[2] for w in wins)) if wins and all(w[0] > 0 for w in wins) else ("", 0, 0)

    def pauses(self):
        """The allowances that are used up now: [{"instance", "label", "allowance", "scope": "account" or "model", "model", "until", "at":
        when that was seen, "guess": no reset time came with it}]. As narrow as is known: behind a proxy the model decides which
        account is asked, and another model that worked since proves that the account itself isn't empty. "allowance" is only given
        when the limit surely happened on that account: "" for one from before treehouse saw it."""
        best, worked, now = {}, self.worked(), self.now

        def add(inst, model, asked, **kw):
            info, acc = self.insts.get(inst) or {}, self.accounts.get(inst) or {}
            if (inst, model.lower()) not in best or kw["until"] > best[(inst, model.lower())]["until"]:
                best[(inst, model.lower())] = {"instance": inst, "label": clean(info.get("label") or inst), "scope": "model" if model else "account",
                                               "model": clean(model), "account": acc.get("id") or "",
                                               "allowance": acc.get("id") or "" if asked >= float(acc.get("since") or 0) else "", **kw}
        for x in self.limits.values():
            info, done = self.insts.get(x["instance"]) or {}, worked.get(x["instance"]) or {}
            if x["asked"] < self._from(x["instance"]) or done.get(x["model"].lower(), 0) > x["at"]:
                continue
            last = max(done.values(), default=0)
            narrow = info.get("billing") == "proxy" or info.get("driver") == "antigravity" or sbroutermoves.MODEL_LIMIT.search(x["message"]) or last > x["at"]
            said, later, read = self.reading(x["instance"], x["at"]) if info.get("billing") != "proxy" else ("", 0, 0)
            later = later if read > last else 0
            until = max(x["reset"] or x["at"] + NO_TIME, later)
            if until > now and not (said == "free" and not narrow):
                add(x["instance"], x["model"] if narrow else "", x["asked"], until=int(until), at=x["at"], guess=not x["reset"] and not later)
        for sid in self.insts:
            said, later, read = self.reading(sid, now - 3600)
            if said == "used" and read > max((worked.get(sid) or {}).values(), default=0) and (sid, "") not in best:
                add(sid, "", read, until=int(later), at=read, guess=False)
        return [best[k] for k in sorted(best)]

    def held(self, instance, model, pauses):
        """Match the same model as placement. A sibling's launch says nothing about a pinned model."""
        name = str(model or "").strip().lower()
        rows = [p for p in pauses if p["instance"] == instance and p["until"] > self.now
                and (p["scope"] == "account" or p["model"].lower() == name)]
        if not rows:
            return None
        latest = max(p["at"] for p in rows)
        if any(r["instance"] == instance and r["asked"] > latest and r["started"] and r["status"] != "failed"
               and r["model"].strip().lower() == name and self._is_delegate(r["thread"]) for r in self.runs.values()):
            return None
        p = max(rows, key=lambda x: x["until"])
        return {"until": p["until"], "why": _why(p, self.now)}

    def never_started(self, pauses):
        """Delegates that T3 holds at "starting", with "until" and "why"."""
        out = []
        for tid, r in sorted(self.newest.items()):
            if r["status"] == "starting" and not r["started"] and not r["done"] and self.now - r["asked"] > HELD_AFTER and self._is_delegate(tid):
                w, h = self._work(r), self.held(r["instance"], r["model"], pauses)
                if h and not w["closed"]:
                    out.append({**w, **h})
        return out

    def again(self):
        """Delegates that T3 restarted although their work was cancelled or handed over: too late to call off."""
        out = []
        for tid, r in sorted(self.newest.items()):
            if r["again_of"] and r["status"] in sbroutermoves.ACTIVE_RUN_STATUSES and not r["done"] and self._is_delegate(tid):
                w = self._work(r)
                sure, why = self.proof(w)
                if sure or not r["by"] and why.startswith("its task was cancelled"):
                    out.append({**w, "why": why})
        return out

    def proof(self, w):
        """(sure, why): whether this work certainly isn't wanted any more. (False, why): it looks like it, for people to decide.
        (False, ""): no sign of it."""
        handed = self.state["handed"].get(_key(w))
        if handed and handed.get("ts"):
            return True, clean(handed.get("why"), 160) or "its work was handed over"
        times = [self.cancels[(w["parent"], t)] for t in w["tasks"] if (w["parent"], t) in self.cancels]
        if times and max(times) > w["since"]:
            return True, "its task was cancelled"
        first = min((self.runs[r]["done"] for r in w["chain"] if r in self.runs and self.runs[r]["done"]), default=w["since"])
        if times and max(times) > first:
            return False, "its task was cancelled before that restart was asked for"
        if any(self.state["handed"].get(f"{w['thread']}:{r}") for r in w["chain"]):
            return False, "an earlier try of it was handed over"
        if any(sbroutermoves.move_key(w["thread"], r) in self.moved for r in w["chain"]):
            return False, "treehouse started a new thread for it"
        mine = [self.subs[t] for t in w["tasks"] if t in self.subs]
        if any(s["status"] == "cancelled" for s in mine):
            return False, "T3 lists its task as cancelled"
        for s in self.subs.values():
            if s["parent"] == w["parent"] and s["task"] not in w["tasks"] and s["at"] > w["since"] and any(
                    m["prompt"] and m["prompt"] == s["prompt"] or m["title"] and m["title"] == s["title"] for m in mine):
                return False, "a later delegate has the same task or title"
        up = self.threads.get(w["parent"]) or {}
        return False, "the thread that started it is archived or deleted" if up.get("gone") else \
            "the thread that started it is settled" if up.get("settled") else ""

    def certain(self, w):
        """The proof that lets treehouse act by itself, "" without one."""
        sure, why = self.proof(w)
        return why if sure else ""


# ---------- what is paused ----------

def _keep(look):
    """Keep what a look found."""
    found, worked = look.pauses(), look.worked()

    def keep(s):
        s.update(v=1, ts=look.now, pauses=found, worked=worked)
        s["accounts"].update({k: a for k, a in look.accounts.items() if (s["accounts"].get(k) or {}).get("id") != a["id"]})
        for k in [k for k, w in s["work"].items() if not isinstance(w, dict) or look.now - float(w.get("ts") or 0) > KEEP]:
            del s["work"][k]
        for k in sorted(s["handed"], key=lambda k: float((s["handed"][k] or {}).get("ts") or 0))[:-500]:
            del s["handed"][k]
    store(look.home)(keep)
    return found


def refresh(home, now=None):
    """Look again and keep it. Returns the pauses; the last known ones when T3 can't be read."""
    now = now or time.time()
    try:
        look = Look(home, now)
        if look.there:
            return _keep(look)
    except (Unavailable, OSError):
        pass
    return [p for p in read_state(home).get("pauses") or [] if isinstance(p, dict)]


def _why(p, now):
    what = f"{p['model']} on {p['label']}" if p.get("scope") == "model" and p.get("model") else p.get("label") or "this sign-in"
    return f"the usage limit of {what} was reached at {clock(p['at'], now)}"


def _rows(v):
    return [p for p in v if isinstance(p, dict)] if isinstance(v, (list, tuple)) else []


def paused_in(rows, instance, model, now, same=""):
    """paused() for the list another machine reports (its _route-info's "paused"). instance: the sign-in's id there. same: match
    this allowance instead of the id. Takes anything: a row that is incomplete or makes no sense counts for nothing."""
    hit, name = [], str(model or "").strip().lower()
    for p in _rows(rows):
        until, at = p.get("until"), p.get("at")
        if any(isinstance(t, bool) or not isinstance(t, (int, float)) for t in (until, at)) or not now < until < now + FURTHEST or not 0 < at < now + 86400:
            continue
        mine = p.get("allowance") == same if same else instance and (p.get("instance") == instance or p.get("sign_in") == _hash("sign-in", instance))
        fits = p.get("scope") == "account" or p.get("scope") == "model" and name and (
            str(p.get("model") or "").lower() == name or p.get("for") == _hash("model", name))
        if mine and fits:
            hit.append({**p, "label": clean(p.get("label")), "model": clean(p.get("model") or model)})
    if not hit:
        return None
    p = max(hit, key=lambda x: x["until"])
    return {"until": int(p["until"]), "why": _why(p, now)}


def paused(home, instance, model="", now=None):
    """{"until", "why"} while this sign-in can't take `model`, else None. Work without an AI sign-in (instance "") is never
    paused. Counts what other machines reported about the same allowance, unless it worked here since. Never raises."""
    now = now or time.time()
    if not instance:
        return None
    try:
        s, mine = read_state(home), allowance(home, instance)
        if not 0 <= now - float(s.get("ts") or 0) < FRESH:
            refresh(home, now)
            s = read_state(home)
        own = paused_in([p for p in _rows(s.get("pauses")) if not mine or p.get("account") in ("", mine)], instance, model, now)
        if own or not mine:
            return own
        import sbplace
        with open(os.path.join(home, sbplace.PEERS_REL)) as f:
            peers = json.load(f)
        since = float((s["worked"].get(instance) or {}).get(str(model or "").strip().lower()) or 0)
        told = [p for i in peers.values() if isinstance(i, dict) for p in _rows(i.get("paused"))
                if isinstance(p.get("at"), (int, float)) and p["at"] >= since]
        label = (sbrouterusage.provider_instances(home).get(instance) or {}).get("label")
        return paused_in([{**p, "label": clean(label)} for p in told], instance, model, now, same=mine)
    except Exception:  # noqa: BLE001 - the placement hook asks: not knowing must never stop a start
        return None


def export(home, now=None):
    """What another machine may know, for _route-info: hashes and times. No names, labels, models, threads or messages."""
    now = now or time.time()
    return [{"sign_in": _hash("sign-in", p["instance"]), "allowance": p["allowance"], "scope": p["scope"],
             "for": _hash("model", p["model"].lower()) if p["scope"] == "model" else "", "until": p["until"], "at": p["at"]}
            for p in refresh(home, now) if p["until"] > now]


def hand_over(home, thread, run, why):
    """For the parts that know it for certain (a task board, a coordinator): exactly this run's work has a new owner. The next
    pass calls its restart off. `why` is shown to people."""
    store(home)(lambda s: s["handed"].__setitem__(f"{thread}:{run}", {"why": clean(why, 160), "ts": time.time()}))


# ---------- calling a restart off ----------

CONFLICT = "Something newer happened in the thread at the moment it was settled (a turn, a message or a restart request). treehouse leaves it as it is."
NOT_NOW = {"ok": False, "state": "unavailable", "message": "T3's records can't be read right now, so nothing was changed. Try again in a minute."}


def call_off(home, thread, now=None, t3=sbroutermoves._default_t3_exec, automatic=False, run=None, request=None, far=False):
    """Settle the thread, which switches T3's restart off, and look whether it did. {"ok", "state", "message"}; "off" is the
    only success, "none" says that no restart is planned. run, request: what this was decided for; nothing is done when the
    thread is at another one. automatic: nobody typed this. Then it needs both, and proof, read here once more (far: the asking
    machine has the proof)."""
    now = now or time.time()
    try:
        look = Look(home, now, thread)
        w = next(iter(look.stopped()), None)
    except Unavailable:
        return dict(NOT_NOW)
    t, last, asked = look.threads.get(thread), look.newest.get(thread) or {}, look.request(thread)
    if not t:
        return {"ok": False, "state": "unknown", "message": "This machine's T3 has no thread with that id."}
    if automatic and not (run and request) or run is not None and (last.get("run") or "") != run or request is not None and asked != request:
        return {"ok": False, "state": "changed", "message": "A newer turn started there or its restart was planned anew, so nothing was changed."}
    if not w:
        if last.get("status") in sbroutermoves.ACTIVE_RUN_STATUSES:
            return {"ok": False, "state": "started", "message": "It already runs again. Stop it with task_cancel and its task id."}
        if t["settled"] or t["gone"]:
            return {"ok": True, "state": "off", "message": "Nothing restarts there: the thread is settled or archived."}
        return {"ok": False, "state": "none", "message": "No delegate that stopped on a usage limit has that id."}
    if w["question"]:
        return {"ok": False, "state": "question", "message": "It waits for an answer in its thread, so nothing restarts it and nothing was changed."}
    if w["queued"]:
        return {"ok": False, "state": "queued", "message": "A message waits in its thread, so somebody still wants it, and nothing was changed. "
                                                           "task_cancel with its task id stops the delegate and what waits."}
    if automatic and (not w["by_itself"] or far and not w["pure"]):
        return {"ok": False, "state": "asked-for", "message": "Somebody asked for this restart, so it stays."}
    if automatic and not far and not look.certain(w):
        return {"ok": False, "state": "changed", "message": "It isn't certain any more that nobody wants it, so nothing was changed."}
    if not w["plan"]:
        return {"ok": True, "state": "none", "message": "Nothing restarts it by itself."}
    t3(["thread", "settle", thread], timeout=30)
    try:
        after = Look(home, now, thread)
    except Unavailable:
        return {"ok": False, "state": "unavailable", "message": "T3 was told to settle the thread, but its records can't be read right now. box paused shows later "
                                                                "whether the restart is off."}
    settled, then = (after.threads.get(thread) or {}).get("settled"), after.request(thread)
    same = (after.newest.get(thread) or {}).get("run") == w["run"] and thread not in after.queued and thread not in after.questions and (
        then == asked or not asked and then.startswith(BY_T3))
    if settled and same:
        return {"ok": True, "state": "off", "message": f"\"{w['title']}\" won't restart by itself. Its thread is settled, nothing is deleted: a new message there starts it again."}
    if settled:
        _put(home, w, "conflict", now)
        return {"ok": False, "state": "conflict", "message": f"{CONFLICT} Look in the thread ({_id(w)}); if the work is still wanted, write there."}
    if same:
        return {"ok": False, "state": "failed", "message": "T3 didn't settle the thread, so the restart still stands. Try again in a minute."}
    return {"ok": False, "state": "changed", "message": "Something newer happened in that thread at the same moment. It isn't settled, and nothing more was done."}


# ---------- delegates on other machines ----------

class Far:
    """The other machines, one method per question, so the tests can replace them."""

    def __init__(self, sb, cfg, user, home):
        import sbplace
        self.world = sbplace.World(sb, cfg, user, home)

    def name(self, env):
        return (self.world.claims().get(env) or ("",))[0]

    def ask(self, name, *args, timeout=20):
        """`box paused ARGS --json` there; None when it doesn't answer, or couldn't look itself."""
        import sbmulti
        import sbworkspace
        try:
            r = subprocess.run(["ssh", *sbmulti.SSH_OPTS, "-o", "ConnectTimeout=3", self.world.dest(name),
                                shlex.join([sbworkspace.BOX, "paused", *args, "--json"])],
                               capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            d = json.loads(r.stdout)
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            return None
        return d if isinstance(d, dict) and d.get("state") != "unavailable" and not d.get("unavailable") else None


def _far_open(look):
    """Delegates elsewhere without a last word yet."""
    out = []
    for w in look.far():
        e = look.state["work"].get(_key(w)) or {}
        if e.get("state") in LAST_WORD or e.get("state") == "none" and 0 <= look.now - float(e.get("ts") or 0) < ASK_AGAIN:
            continue
        out.append(w)
    return out


def _far_hit(ans, w):
    """This delegate in what its machine reports: the same thread, and the run this machine knows is one of its tries."""
    return next((x for x in _rows((ans or {}).get("restarts")) if x.get("thread") == w["thread"] and w["run"]
                 and isinstance(x.get("chain"), list) and w["run"] in x["chain"]), None)


def _far_cancel(far, name, hit, *more, timeout=45):
    """Ask that machine to call off exactly the run and request it reported. None: no answer."""
    if not isinstance(hit.get("run"), str) or not isinstance(hit.get("request"), str):
        return None
    r = far.ask(name, "cancel", hit["thread"], *more, f"--run={hit['run']}", f"--request={hit['request']}", timeout=timeout)
    return r if r and isinstance(r.get("state"), str) else None


def _sweep_far(look, far, left, out):
    home, now, todo = look.home, look.now, {}

    def tried(w):
        return float((look.state["work"].get(_key(w)) or {}).get("tried") or 0)
    for w in _far_open(look):
        if w["run"] and look.certain(w):
            todo.setdefault(far.name(w["env"]), []).append(w)
    for name, rows in sorted(todo.items(), key=lambda x: min(map(tried, x[1]))):
        ans = far.ask(name, "list", "--here", timeout=min(20, left())) if name and left() >= 10 else None
        for w in sorted(rows, key=tried):
            hit, state = _far_hit(ans, w), "none"
            if left() < 10:             # not tried, so it goes first the next time
                out["left"] += 1
                continue
            if ans is None:
                state = "far"
            elif hit and hit.get("plan"):
                try:                # the proof once more, right before the other machine acts on it
                    one = Look(home, now, w["parent"])
                    sure = next((one.certain(x) for x in one.far() if x["task"] == w["task"] and x["run"] == w["run"]), "")
                except Unavailable:
                    sure = ""
                r = _far_cancel(far, name, hit, "--automatic", timeout=min(45, left())) if sure else None
                state = r["state"] if r and r["state"] in LAST_WORD else "far"
            _put(home, w, state, now, on=name, why=look.certain(w), tried=now)
            out["off" if state == "off" else "asked"].append(w["thread"])
            out["left"] += state == "far"


def sweep(home, now=None, t3=sbroutermoves._default_t3_exec, far=None, budget=PASS_TIME, tick=time.monotonic):
    """The pass every 10 minutes: look once, and call off what certainly isn't wanted. Starts nothing new after `budget` seconds;
    the rest, and what didn't work, takes its turn in the next pass."""
    now, end = now or time.time(), tick() + budget
    out = {"off": [], "asked": [], "left": 0}
    try:
        look = Look(home, now)
    except Unavailable:
        return {**out, "unavailable": True}
    if not look.there:
        return out
    _keep(look)

    def order(w):
        return float((look.state["work"].get(_key(w)) or {}).get("tried") or 0), w["plan"]
    todo = sorted((w for w in look.stopped() if w["plan"] and w["by_itself"] and not w["question"] and not w["queued"] and look.certain(w)), key=order)
    # Slow ones here must not use up the time of the other machines, pass after pass.
    stop = end - (budget / 3 if far and any(w["run"] and look.certain(w) for w in _far_open(look)) else 0)
    for i, w in enumerate(todo):
        if stop - tick() < 5:
            out["left"] += len(todo) - i
            break
        r = call_off(home, w["thread"], now, lambda a, timeout=30: t3(a, timeout=max(1, min(timeout, stop - tick()))),
                     automatic=True, run=w["run"], request=w["request"])
        if r["state"] != "conflict":
            _put(home, w, r["state"], now, tried=now)
        out["off" if r["state"] == "off" else "asked"].append(w["thread"])
    if far:
        _sweep_far(look, far, lambda: end - tick(), out)
    return out


# ---------- what people and agents see ----------

def overview(home, now=None, far=None):
    """{"pauses", "restarts", "again", "held", "stopped", "far", "conflicts"}: everything `box paused` shows.
    "unavailable": T3's records couldn't be read, so the lists say nothing."""
    now = now or time.time()
    d = {k: [] for k in ("restarts", "again", "held", "stopped", "far")}
    try:
        look = Look(home, now)
    except Unavailable:
        look = None
    if look and look.there:
        pauses, others = _keep(look), _far_open(look) if far else []
        for w in look.stopped():
            sure, why = look.proof(w)
            auto = bool(w["plan"] and w["by_itself"] and sure and not w["question"] and not w["queued"])
            d["restarts" if w["plan"] else "stopped"].append({**{k: w[k] for k in (*SHOWN, "reset", "plan", "by_itself", "pure", "chain", "request", "question", "queued", "moved")},
                                                             "taken_over": why, "sure": sure, "calls_off": auto})
        d["held"] = [{k: w[k] for k in (*SHOWN, "asked", "until", "why")} for w in look.never_started(pauses)]
        d["again"] = [{k: w[k] for k in (*SHOWN, "why")} for w in look.again()]
        names, said = {w["env"]: clean(far.name(w["env"])) for w in others}, {}

        def ask(n):
            said[n] = far.ask(n, "list", "--here")
        ts = [threading.Thread(target=ask, args=(n,), daemon=True) for n in {n for n in names.values() if n}]
        for t in ts:
            t.start()
        for t in ts:
            t.join(25)
        for w in others:
            name, ans = names[w["env"]], said.get(names[w["env"]])
            hit = _far_hit(ans, w)
            if hit or ans is None:
                d["far"].append({**{k: w[k] for k in SHOWN}, "on": name or "another machine", "plan": hit["plan"] if hit and type(hit.get("plan")) in (int, float) else 0, "answers": ans is not None})
    else:
        pauses = [p for p in read_state(home).get("pauses") or [] if isinstance(p, dict) and float(p.get("until") or 0) > now]
    work = [w for w in read_state(home)["work"].values() if w.get("thread")]
    new = [w for w in work if now - float(w.get("ts") or 0) < 86400]
    d["again"] += [{**{k: w.get(k) or "" for k in (*SHOWN, "why")}, "on": w.get("on") or ""} for w in new if w.get("state") == "started" and w.get("on")]
    return {**d, "pauses": pauses, "conflicts": [{k: w.get(k) or "" for k in (*SHOWN, "on")} for w in new if w.get("state") == "conflict"],
            **({} if look else {"unavailable": True})}


def _id(w):
    return shlex.quote(clean(w["thread"], 400))


def overview_text(d, now=None):
    now, out = now or time.time(), []
    for p in d["pauses"]:
        out.append(f"{clean(p.get('label'))}{' with ' + clean(p['model']) if p['scope'] == 'model' and p['model'] else ''}: used up"
                   + (f", no time given; treehouse looks again at {clock(p['until'], now)}" if p["guess"] else f" until about {clock(p['until'], now)}"))
    for w in d["held"]:
        out.append(f"Not started: \"{w['title']}\" waits in T3 until about {clock(w['until'], now)}, because {w['why']}. To go on now: task_cancel it "
                   "and start it on another provider, or do it yourself.")
    for w in d["again"]:
        out.append(f"Runs again{' on ' + clean(w['on']) if w.get('on') else ''}, although {w['why']}: \"{w['title']}\". Stop it: task_cancel {clean(w['task'], 400)}")
    for w in d["restarts"]:
        out.append(f"Restarts by itself {'at ' + clock(w['plan'], now) if w['plan'] > now else 'any moment now'}: \"{w['title']}\""
                   + (f" ({w['taken_over']})" if w["taken_over"] else "")
                   + (". treehouse calls that off within 10 minutes." if w["calls_off"] else f". Not wanted any more: box paused cancel {_id(w)}"))
    for w in d["far"]:
        out.append(f"On {w['on']}: \"{w['title']}\" " + (f"restarts by itself at {clock(w['plan'], now)}." if w["plan"] else
                   "failed, and that machine can't say now whether it restarts there.") + f" Not wanted any more: box paused cancel {_id(w)}")
    for w in d["stopped"]:
        out.append(f"Stopped by a limit: \"{w['title']}\"" + (f" ({w['taken_over']})" if w["taken_over"] else "") + ". " + (
            "It waits for an answer in its thread." if w["question"] else "A message waits in its thread." if w["queued"] else
            ("Its thread uses another provider now, so T3 won't restart it" if w["moved"] else "Nothing restarts it")
            + f". A message in its thread goes on with it: {_id(w)}"))
    for w in d["conflicts"]:
        out.append(f"Look at \"{clean(w['title'])}\"{' on ' + clean(w['on']) if w['on'] else ''}: {CONFLICT} If the work is still wanted, write there: {_id(w)}")
    if d.get("unavailable"):
        out.append("T3's records can't be read right now, so this may not be everything. Try again in a minute.")
    return "\n".join(out) or "No usage limit holds anything up."


def status_line(home, now=None):
    """One line for `box status`, "" when nothing waits. This machine only, and never an error."""
    now = now or time.time()
    try:
        d = overview(home, now)
    except Exception:  # noqa: BLE001 - one line less, never a broken status
        return ""
    parts = [f"{len(d[k])} {words}" for k, words in (("held", "not started"), ("restarts", "restarting by themselves"),
                                                     ("again", "running again although others have the work"),
                                                     ("conflicts", "to look at")) if d[k]]
    times = [w["until"] for w in d["held"]] + [w["plan"] for w in d["restarts"]]
    return (f"Delegates stopped by a usage limit: {', '.join(parts)}" + (f", the next about {clock(max(now, min(times)), now)}" if times else "")
            + " (box paused)") if parts else ""


def start_note(home, thread, instance, model="", now=None):
    """What the placement hook adds to its answer when `thread` starts a delegate on `instance`: that T3 would hold it, and
    which earlier delegates of this thread restart by themselves (starting a new one is when work is taken over). "" is usual."""
    now, out = now or time.time(), []
    try:
        look = Look(home, now)
        pauses = look.pauses()
        h = look.held(instance, model, pauses) if instance else None
        mine = [w for w in look.stopped() if w["plan"] and w["parent"] == thread and not look.certain(w)] if thread else []
    except Exception:  # noqa: BLE001 - the hook's answer goes out without it
        return ""
    if h:
        out.append(f"T3 may hold this delegate at \"starting\" until about {clock(h['until'], now)}, because {h['why']}. "
                   + ("It has no room for this model. " if paused_in(pauses, instance, model, now) else "")
                   + "If it hasn't started after two minutes, task_cancel it and give the work to another provider or do it yourself. "
                     "`box paused` lists what waits.")
    for w in mine[:3]:
        out.append(f"Your earlier delegate \"{w['title']}\" restarts by itself at {clock(w['plan'], now)}. "
                   f"If this start replaces it, call that off: `box paused cancel {_id(w)}`.")
    return " ".join(out)


def _find(home, ref, now):
    """(the delegate, problem) for a whole thread or task id, never for a part of one: its thread, and the run and restart request
    it is at now. "env" when it ran on another machine."""
    try:
        look = Look(home, now)
        rows = {(w["thread"], ""): w for w in look.stopped()}
        rows.update({(w["thread"], w["env"]): w for w in look.far()})
        hit = [k for k, w in rows.items() if ref == w["thread"] or ref in w["tasks"]]
        one = Look(home, now, ref)
    except Unavailable:
        return None, dict(NOT_NOW)
    if len(hit) == 1:
        return rows[hit[0]], None
    if hit:
        return None, {"ok": False, "state": "unknown", "message": "More than one delegate has that id. Give the thread id."}
    if ref in one.threads:
        return {"thread": ref, "run": (one.newest.get(ref) or {}).get("run") or "", "request": one.request(ref)}, None
    return None, {"ok": False, "state": "unknown", "message": "No delegate that stopped on a usage limit has that id. "
                                                                                              "Give the whole id (box paused lists them)."}


def command(home, a, far, now=None, t3=sbroutermoves._default_t3_exec):
    """`box paused cancel`: call_off()'s answer."""
    now = now or time.time()
    if not a.id:
        return {"ok": False, "state": "unknown", "message": "Which one? box paused cancel ID (box paused lists them)."}
    if a.automatic or a.run is not None:       # another machine asks: it names the run and the request
        return call_off(home, a.id, now, t3, automatic=a.automatic, run=a.run or "", request=a.request or "", far=True)
    there, err = _find(home, a.id, now)
    if err:
        return err
    if "env" not in there:
        if a.id != there["thread"]:             # the thread's own id means what it is at now; a task id means that task
            if a.id not in there["of_task"]:
                return {"ok": False, "state": "changed", "message": "That task's thread went on with something newer, so nothing was changed. If that isn't wanted either: "
                                                                    f"box paused cancel {_id(there)}"}
            if not there["pure"]:
                return {"ok": False, "state": "asked-for", "message": "Somebody asked for that work again since, so nothing was changed. If it is really not wanted: "
                                                                      f"box paused cancel {_id(there)}"}
        return call_off(home, there["thread"], now, t3, run=there["run"], request=there["request"])
    name = far.name(there["env"]) if far else ""
    ans = far.ask(name, "list", "--here") if name else None
    silent = {"ok": False, "state": "far", "message": f"{clean(name) or 'That machine'} doesn't answer, so the restart there may still stand. Try again later."}
    if ans is None:
        return silent
    hit = _far_hit(ans, there)
    if not hit:
        return {"ok": False, "state": "changed", "message": f"On {clean(name)} no restart of this task is planned: it ended, or its thread went on with something newer. "
                                                            "Nothing was changed."}
    if hit.get("pure") is not True:
        return {"ok": False, "state": "asked-for", "message": f"Somebody asked for that work again on {clean(name)} since, so nothing was changed. If it is really not wanted: "
                                                              f"box paused cancel {_id(there)}, on {clean(name)}."}
    r = _far_cancel(far, name, hit) or silent
    if r["state"] in LAST_WORD:
        _put(home, there, r["state"], now, on=name)
    return r


def add_parsers(s, sb, cfg, user, home):
    """The argparse hook lib/sbboxcli.py calls."""
    def run(a):
        far = None if a.here or a.automatic or a.run is not None else Far(sb, cfg, user, home)
        if a.op == "list":
            d = overview(home, None, far)
            print(json.dumps(d) if a.json else overview_text(d))
            return
        r = command(home, a, far)
        print(json.dumps(r) if a.json else clean(r.get("message"), 600))
        if not r.get("ok"):
            sys.exit(1)
    x = s.add_parser("paused", help="delegates that wait for a usage limit or restart after it: list, cancel ID")
    x.add_argument("op", nargs="?", default="list", choices=("list", "cancel"))
    x.add_argument("id", nargs="?", help="the delegate's whole thread id or task id")
    x.add_argument("--here", action="store_true", help="only this machine")
    x.add_argument("--automatic", action="store_true", help="cancel, for another machine's pass: only exactly --run and --request, and never a restart somebody asked for")
    x.add_argument("--run")
    x.add_argument("--request")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=run)
