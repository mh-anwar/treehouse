"""Work that waits for a usage limit: which allowance is used up, what restarts by itself, what never started (docs/router.md).

  box paused [--json]        what waits, until when, and what restarts by itself
  box paused cancel ID       that restart doesn't happen (the delegate's thread or task id)
  box paused resume ID       go on with it once the allowance is back, exactly once

What T3 does (0.1.18, from outside there is no way to change it):
  * With its setting for limited threads on, or when somebody asked for it in one thread, T3 notes a restart in the thread
    (limitRecovery: runId, resetAt, autoResume, requestId) and sends "Continue where you left off." after the reset. A settled
    or archived thread is left out, and settling switches a noted restart off. That is the only way T3's command line offers.
  * task_cancel switches it off too, but not in older versions. A delegate on another machine is noted in that machine's T3.
  * It holds new delegates of a sign-in that hit a limit: their run stays at "starting" without a start time. A pool of accounts
    behind one sign-in is one sign-in to T3.

Rules here: T3's database is only read. A restart is called off only when its work was certainly taken over or cancelled, and
only one T3 planned by itself; anything less is shown, never acted on. A reset time is a reason to look again, not proof.
Nothing here calls a model to find out. Stdlib only.
"""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time

import sbbalance
import sbroutermoves
import sbrouterusage

STATE_REL = os.path.join(".sharedbox", "pauses.json")      # {"v", "ts", "pauses": [...], "work": {thread:run: {...}}, "handed"}
LOOK_BACK = 8 * 86400      # a weekly limit, and a day
FRESH = 30                 # what T3's database said this long ago will do for the placement hook
NO_TIME = 3600             # a limit that came without a reset time: look again after this
HELD_AFTER = 120           # "starting" for less than this is an ordinary start
OVERDUE = 86400            # T3 plans no restart for a limit that reset longer ago than this
CLAIM_GONE = 300           # a resume that was claimed this long ago and has no outcome: its process died
ONE_AT_A_TIME = 1800       # after a reset nobody confirmed, one piece of work goes first for this long
KEEP = 9 * 86400           # finished entries, so that a late notice still finds them
MODEL_LIMIT = re.compile(r"\b(?:opus|sonnet|haiku|fable)\b[^.\n]{0,20}\blimit|credentials for model ", re.I)
LIMIT_TEXT = re.compile(r"limit|quota|\b429\b|cooling down|out of usage", re.I)
FINAL = ("off", "none", "asked-for", "started")      # what another machine answered once and for all
GO_ON = "Continue where you left off. Check `git status` first: the last turn stopped in the middle."


def _ts(v):
    return sbroutermoves._iso_ts(v)


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t))


def clock(t, now):
    """05:30, or Thu 05:30 on another day (this machine's time, which `date` shows too)."""
    same = time.localtime(t)[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same else "%a %H:%M", time.localtime(t))


# ---------- the account's private state ----------

def store(home):
    return sbbalance.locked_store(os.path.join(home, STATE_REL))


def read_state(home):
    try:
        with open(os.path.join(home, STATE_REL)) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def _work(state):
    if not isinstance(state.get("work"), dict):
        state["work"] = {}
    return state["work"]


# ---------- which allowance ----------

def allowance(home, instance, insts=None):
    """An id for the account behind a sign-in, the same on every machine that uses it, or "" when it isn't known. A short
    hash: other machines may see it, and it leads back to no address, account or sign-in."""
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
                raw = str((json.load(f).get("tokens") or {}).get("account_id") or "")
        elif info.get("driver") == "claudeAgent":
            own, shared = info.get("home_path"), os.path.join(home, ".config", "treehouse", "claude-token")
            if not own and os.path.exists(shared):
                with open(shared) as f:
                    raw = f.read(4096).strip()
            else:
                with open(os.path.join(own or home, ".claude.json")) as f:
                    raw = str((json.load(f).get("oauthAccount") or {}).get("accountUuid") or "")
    except (OSError, ValueError, AttributeError):
        raw = ""
    return hashlib.sha256(f"treehouse allowance {info.get('driver')} {raw}".encode()).hexdigest()[:16] if raw else ""


# ---------- reading T3 (read-only) ----------

def _open(home):
    """A read-only connection, or None: no T3 here, or a version this doesn't know."""
    path = sbroutermoves.db_path(home)
    if not os.path.exists(path):
        return None
    con = sbroutermoves._open_ro(path)
    if not sbroutermoves.check_schema(con):
        con.close()
        return None
    return con


def _auto(home):
    """T3's setting that restarts every limited thread."""
    try:
        with open(os.path.join(sbrouterusage.t3_base(home), "settings.json")) as f:
            return json.load(f).get("autoResumeLimitedThreads") is True
    except (OSError, ValueError, AttributeError):
        return False


def _limits(con, now):
    """Every run that ended on a usage limit lately: [{"thread", "run", "instance", "model", "at", "reset", "message"}]."""
    out = []
    for tid, rid, item, inst, run, done, asked in con.execute("""
            SELECT i.thread_id, i.run_id, i.payload_json, r.provider_instance_id, r.payload_json, r.completed_at, r.requested_at
            FROM orchestration_v2_projection_turn_items i JOIN orchestration_v2_projection_runs r ON r.run_id = i.run_id
            WHERE i.type = 'error' AND i.status = 'failed' AND r.status = 'failed'
              AND CASE WHEN json_valid(i.payload_json) THEN json_extract(i.payload_json, '$.failure.class') = 'usage_limit' ELSE 0 END
              AND COALESCE(r.completed_at, r.requested_at) > ?""", (_iso(now - LOOK_BACK),)):
        f, r = json.loads(item).get("failure") or {}, json.loads(run or "{}")
        out.append({"thread": tid, "run": rid, "instance": str(inst or r.get("providerInstanceId") or ""),
                    "model": str((r.get("modelSelection") or {}).get("model") or ""), "at": _ts(done or asked),
                    "reset": _ts(f.get("resetAt")), "message": str(f.get("message") or "")})
    return out


def _worked(con, instance, since):
    """Models that finished a turn on this sign-in which began after `since`."""
    return {str(m or "").lower() for (m,) in con.execute("""
        SELECT DISTINCT json_extract(payload_json, '$.modelSelection.model') FROM orchestration_v2_projection_runs
        WHERE provider_instance_id = ? AND status = 'completed' AND requested_at > ?""", (instance, _iso(since)))}


def _reading(home, instance, since, now):
    """What the provider's own usage reading says since then: ("free", 0), ("used", reset) or ("", 0) without one."""
    sub = (sbrouterusage.read_state(home).get("subs") or {}).get(instance) or {}
    wins = [w for w in sub.get("windows") or () if isinstance(w, dict) and w.get("left") is not None
            and since < float(w.get("read_at") or 0) <= now + 60]
    empty = [float(w.get("resets_at") or 0) for w in wins if float(w["left"]) <= 0 and float(w.get("resets_at") or 0) > now]
    return ("used", max(empty)) if empty else ("free", 0) if wins and all(float(w["left"]) > 0 for w in wins) else ("", 0)


def find_pauses(home, con, now):
    """The allowances that are used up now: [{"instance", "label", "allowance", "scope": "account" or "model", "model", "until",
    "at", "guess": no reset time came with it}]. As narrow as is known: behind a proxy the model decides which account is asked,
    and another model that worked since proves that the account itself isn't empty."""
    insts, best = sbrouterusage.provider_instances(home), {}
    for x in _limits(con, now):
        until = x["reset"] or x["at"] + NO_TIME
        info = insts.get(x["instance"]) or {}
        said, later = _reading(home, x["instance"], x["at"], now) if info.get("billing") != "proxy" else ("", 0)
        until = max(until, later)
        if until <= now or said == "free":
            continue
        worked, model = _worked(con, x["instance"], x["at"]), x["model"].lower()
        if model in worked:
            continue
        narrow = info.get("billing") == "proxy" or info.get("driver") == "antigravity" or MODEL_LIMIT.search(x["message"]) or worked
        key = (x["instance"], model if narrow else "")
        if key not in best or until > best[key]["until"]:
            best[key] = {"instance": x["instance"], "label": info.get("label") or x["instance"], "scope": "model" if narrow else "account",
                         "model": x["model"] if narrow else "", "until": int(until), "at": int(x["at"]), "guess": not x["reset"] and not later,
                         "allowance": allowance(home, x["instance"], insts)}
    for sid, info in insts.items():
        said, later = _reading(home, sid, now - 3600, now)
        if said == "used" and (sid, "") not in best:
            best[(sid, "")] = {"instance": sid, "label": info["label"], "scope": "account", "model": "", "until": int(later),
                               "at": int(now), "guess": False, "allowance": allowance(home, sid, insts)}
    return [best[k] for k in sorted(best)]


def refresh(home, now=None):
    """Look again and keep it. Returns the pauses; the last known ones when T3's database can't be read."""
    now = now or time.time()
    try:
        con = _open(home)
        try:
            found = find_pauses(home, con, now) if con else []
        finally:
            if con:
                con.close()
    except (sqlite3.Error, OSError, ValueError):
        return [p for p in read_state(home).get("pauses") or [] if isinstance(p, dict)]

    def keep(s):
        s.update(v=1, ts=now, pauses=found)
        for k in [k for k, w in _work(s).items() if now - float(w.get("ts") or 0) > KEEP]:
            del s["work"][k]
    store(home)(keep)
    return found


def _why(p, now):
    what = f"{p['model']} on {p['label']}" if p.get("scope") == "model" and p.get("model") else p.get("label") or "this sign-in"
    return f"the usage limit of {what} was reached at {clock(p['at'], now)}"


def paused_in(rows, instance, model, now, same=""):
    """paused() for a list of pauses, such as the one another machine reports (export). same: also count this allowance."""
    hit = [p for p in rows or () if isinstance(p, dict) and float(p.get("until") or 0) > now
           and (p.get("instance") == instance and not same or same and p.get("allowance") == same)
           and (p.get("scope") != "model" or str(p.get("model") or "").lower() == str(model or "").strip().lower())]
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
        s = read_state(home)
        rows = s.get("pauses") if 0 <= now - float(s.get("ts") or 0) < FRESH else refresh(home, now)
        own = paused_in(rows, instance, model, now)
        mine = allowance(home, instance)
        if own or not mine:
            return own
        import sbplace
        with open(os.path.join(home, sbplace.PEERS_REL)) as f:
            peers = json.load(f)
        told = [p for i in peers.values() if isinstance(i, dict) for p in i.get("paused") or ()
                if isinstance(p, dict) and p.get("allowance") == mine]
        con = _open(home) if told else None
        if con:
            try:
                told = [p for p in told if str(model or "").lower() not in _worked(con, instance, float(p.get("at") or 0))]
            finally:
                con.close()
        return paused_in(told, instance, model, now, same=mine)
    except Exception:  # noqa: BLE001 - the placement hook asks: not knowing must never stop a start
        return None


def export(home, now=None):
    """What another machine may know (goes in _route-info as "paused"): no thread, title, address or message."""
    now = now or time.time()
    return [{k: p[k] for k in ("instance", "label", "allowance", "scope", "model", "until", "at")}
            for p in refresh(home, now) if p["until"] > now]


# ---------- delegates that stopped, wait or restart ----------

def _delegates(con, where, args):
    """Delegates by their newest run: [(thread id, thread, run id, run row, run, task id, parent id, parent's environment)]."""
    for tid, tj, arch, gone, rid, status, asked, done, inst, rj in con.execute(f"""
            SELECT t.thread_id, t.payload_json, t.archived_at, t.deleted_at, r.run_id, r.status, r.requested_at, r.completed_at,
                   r.provider_instance_id, r.payload_json
            FROM orchestration_v2_projection_runs r JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
            WHERE {where} AND r.ordinal = (SELECT MAX(ordinal) FROM orchestration_v2_projection_runs x WHERE x.thread_id = r.thread_id)
              AND (json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
                   OR json_type(t.payload_json, '$.delegatedFrom') = 'object')""", args).fetchall():
        t, r = json.loads(tj), json.loads(rj or "{}")
        far = t.get("delegatedFrom") if isinstance(t.get("delegatedFrom"), dict) else {}
        row = con.execute("SELECT subagent_id, thread_id FROM orchestration_v2_projection_subagents WHERE child_thread_id = ? "
                          "ORDER BY updated_at DESC LIMIT 1", (tid,)).fetchone()
        yield {"thread": tid, "run": rid, "task": row[0] if row else "", "status": status,
               "parent": row[1] if row else str(far.get("threadId") or (t.get("lineage") or {}).get("parentThreadId") or ""),
               "parent_env": str(far.get("environmentId") or ""), "title": str(t.get("title") or "")[:80],
               "instance": str(inst or r.get("providerInstanceId") or ""),
               "model": str((r.get("modelSelection") or {}).get("model") or ""), "asked": _ts(asked), "done": _ts(done),
               "started": r.get("startedAt"), "again_of": r.get("usageLimitContinuationOfRunId") or "",
               "closed": bool(arch or gone or t.get("settledOverride") == "settled" or t.get("settledAt")),
               "reopened": t.get("settledOverride") == "active", "snooze": _ts(t.get("snoozedUntil")),
               "recovery": t.get("limitRecovery") if isinstance(t.get("limitRecovery"), dict) else {}}


def _first_stop(con, w):
    """When this piece of work stopped first: a restart that ran into the limit again belongs to the same stop."""
    at, before, seen = w["done"] or w["asked"], w["again_of"], set()
    while before and before not in seen:
        seen.add(before)
        row = con.execute("SELECT completed_at, payload_json FROM orchestration_v2_projection_runs WHERE run_id = ?", (before,)).fetchone()
        if not row:
            break
        at, before = _ts(row[0]) or at, json.loads(row[1] or "{}").get("usageLimitContinuationOfRunId")
    return at


def stopped(home, con, now, thread=""):
    """Delegates whose newest run ended on a usage limit and that are still open. "plan": when T3 restarts it, 0 when it
    doesn't; "by_itself": T3 planned that, nobody asked for it in the thread."""
    limits, auto, out = {x["run"]: x for x in _limits(con, now)}, _auto(home), []
    for w in _delegates(con, "r.status = 'failed' AND COALESCE(r.completed_at, r.requested_at) > ?" + (" AND t.thread_id = ?" if thread else ""),
                        (_iso(now - LOOK_BACK), *([thread] if thread else []))):
        x = limits.get(w["run"])
        if not x or w["closed"]:
            continue
        lr = w["recovery"]
        noted = lr.get("runId") == w["run"]
        up = _parent(con, w)
        will = lr.get("autoResume") is True if noted else auto and x["reset"] > now - OVERDUE and not up["closed"]
        reset = _ts(lr.get("resetAt")) if noted else x["reset"]
        plan = max(reset, w["snooze"]) if will and reset else 0
        out.append({**w, "reset": reset, "plan": plan, "since": _first_stop(con, w), "parent_gone": up["gone"], "parent_closed": up["closed"],
                    "by_itself": not w["reopened"] and (not noted or str(lr.get("requestId") or "limit-arm:").startswith("limit-arm:"))})
    return out


def again(home, con, now):
    """Delegates that T3 restarted although their work was certainly taken over before: too late to call off."""
    out = []
    marks = ", ".join("?" for _ in sbroutermoves.ACTIVE_RUN_STATUSES)
    for w in _delegates(con, f"r.status IN ({marks}) AND r.completed_at IS NULL AND r.requested_at > ? "
                             "AND json_extract(r.payload_json, '$.usageLimitContinuationOfRunId') IS NOT NULL",
                        (*sbroutermoves.ACTIVE_RUN_STATUSES, _iso(now - LOOK_BACK))):
        up = _parent(con, w)
        sure, why = taken_over(home, con, {**w, "since": _first_stop(con, w), "parent_gone": up["gone"], "parent_closed": up["closed"]})
        if sure:
            out.append({**w, "why": why})
    return out


def _parent(con, w):
    row = con.execute("SELECT payload_json, archived_at, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                      (w["parent"],)).fetchone()
    t = json.loads(row[0]) if row else {}
    gone = bool(row and (row[1] or row[2]))
    return {"gone": gone, "closed": gone or t.get("settledOverride") == "settled"}


def taken_over(home, con, w):
    """(sure, why): whether somebody else has this work. (False, why): it looks like it, so say it and leave the restart alone.
    (False, ""): no sign of it. `w` needs thread, run, task, parent, since, title, parent_gone and parent_closed."""
    handed = (read_state(home).get("handed") or {}).get(w["thread"])
    if isinstance(handed, dict) and handed.get("run") == w["run"]:
        return True, handed.get("why") or "its work was handed over"
    if any(e.get("key") == sbroutermoves.move_key(w["thread"], w["run"]) and e.get("state") == "done" and e.get("new_thread_id")
           for e in sbroutermoves.read_journal(home)):
        return True, "treehouse continued it in a new thread"
    if w["task"]:
        # The call itself is the proof: T3 answers "failed" for a task that had already failed.
        if con.execute("""SELECT 1 FROM orchestration_v2_projection_turn_items WHERE thread_id = ? AND type = 'dynamic_tool'
                          AND json_extract(payload_json, '$.toolName') LIKE '%task_cancel' AND json_extract(payload_json, '$.input.taskId') = ?
                          AND json_extract(payload_json, '$.startedAt') > ? LIMIT 1""", (w["parent"], w["task"], _iso(w["since"]))).fetchone():
            return True, "its task was cancelled"
        rows = {i: (json.loads(p), s) for i, p, s in con.execute(
            "SELECT subagent_id, payload_json, status FROM orchestration_v2_projection_subagents WHERE thread_id = ? AND origin = 'app_owned'",
            (w["parent"],))}
        me, status = rows.pop(w["task"], ({}, ""))
        if status == "cancelled":
            return True, "its task was cancelled"
        same = [(p, s) for p, s in rows.values() if me.get("prompt") and p.get("prompt") == me["prompt"]]
        later = [(p, s) for p, s in same if _ts(p.get("startedAt")) > w["since"]]
        if len(same) == len(later) and any(s == "completed" for _, s in later):
            return True, "a later delegate with the same task finished it"
        if later or any(p.get("title") and p.get("title") == me.get("title") and _ts(p.get("startedAt")) > w["since"] for p, _ in rows.values()):
            return False, "a later delegate has the same task or title"
    if w["parent_gone"]:
        return True, "the thread that started it is archived or deleted"
    return (False, "the thread that started it is settled") if w["parent_closed"] else (False, "")


def hand_over(home, thread, run, why):
    """For the parts that know it for certain (a task board, a coordinator): this run's work has a new owner. The next pass
    calls its restart off. `why` is shown to people."""
    store(home)(lambda s: s.setdefault("handed", {}).update({thread: {"run": run, "why": str(why)[:160], "ts": int(time.time())}}))


def held(home, con, instance, now, pauses=None):
    """{"until", "why"} while T3 keeps new delegates of this sign-in back. Wider than paused(): T3 may hold every model of a
    sign-in for one empty account. Over as soon as a delegate has started there since. None when it holds nothing."""
    rows = [p for p in (find_pauses(home, con, now) if pauses is None else pauses) if p["instance"] == instance and p["until"] > now]
    if not rows:
        return None
    if con.execute("""SELECT 1 FROM orchestration_v2_projection_runs r JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
                      WHERE r.provider_instance_id = ? AND r.requested_at > ? AND json_extract(r.payload_json, '$.startedAt') IS NOT NULL
                        AND r.status != 'failed' AND (json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
                             OR json_type(t.payload_json, '$.delegatedFrom') = 'object') LIMIT 1""",
                   (instance, _iso(max(p["at"] for p in rows)))).fetchone():
        return None
    p = max(rows, key=lambda x: x["until"])
    return {"until": p["until"], "why": _why(p, now)}


def never_started(home, con, now, pauses):
    """Delegates that T3 holds at "starting": the ones above plus "until" and "why"."""
    out = []
    for w in _delegates(con, "r.status = 'starting' AND r.completed_at IS NULL AND r.requested_at > ?", (_iso(now - LOOK_BACK),)):
        h = held(home, con, w["instance"], now, pauses) if not w["started"] and now - w["asked"] > HELD_AFTER and not w["closed"] else None
        if h:
            out.append({**w, **h})
    return out


# ---------- calling a restart off ----------

def _look(home, thread, now):
    """(this delegate as stopped() has it, or None; the newest run's id; its status; whether the thread is settled)."""
    con = _open(home)
    if not con:
        return None, "", "", False
    try:
        w = next(iter(stopped(home, con, now, thread)), None)
        row = con.execute("SELECT run_id, status FROM orchestration_v2_projection_runs WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 1",
                          (thread,)).fetchone() or ("", "")
        t = con.execute("SELECT json_extract(payload_json, '$.settledOverride') FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (thread,)).fetchone() or ("",)
        return w, row[0], row[1], t[0] == "settled"
    finally:
        con.close()


def _note(home, w, state, now, **kw):
    def put(s):
        old = _work(s).get(f"{w['thread']}:{w['run']}") or {}
        s["work"][f"{w['thread']}:{w['run']}"] = {**old, **{k: w.get(k) for k in ("thread", "run", "task", "parent", "title", "instance", "model")},
                                                 "state": state, "ts": int(now), **kw}
    store(home)(put)


def call_off(home, thread, now=None, why="", t3=sbroutermoves._default_t3_exec, only_automatic=False):
    """Settle the thread, which switches T3's restart off, and look whether it did. {"ok", "state", "message"}; state "off",
    "started" (too late), "asked-for" (only_automatic, and somebody wants it), "none" or "failed"."""
    now = now or time.time()
    w, run, status, settled = _look(home, thread, now)
    if not w:
        if settled:
            return {"ok": True, "state": "off", "message": "Nothing restarts there: the thread is settled."}
        if status in sbroutermoves.ACTIVE_RUN_STATUSES:
            return {"ok": False, "state": "started", "message": "It already runs again. Stop it with task_cancel and its task id."}
        return {"ok": False, "state": "none", "message": "No delegate that stopped on a usage limit has that id."}
    if only_automatic and not w["by_itself"]:
        return {"ok": False, "state": "asked-for", "message": "Somebody asked for this restart in the thread itself, so it stays."}
    if not w["plan"]:
        if (_work(read_state(home)).get(f"{thread}:{run}") or {}).get("state") == "wanted":
            _note(home, w, "off", now, why=why)
        return {"ok": True, "state": "none", "message": "Nothing restarts it by itself."}
    rc, _, _ = t3(["thread", "settle", thread], timeout=30)
    _, after, status, settled = _look(home, thread, now)
    if after != run and status in sbroutermoves.ACTIVE_RUN_STATUSES:
        _note(home, w, "started", now)
        return {"ok": False, "state": "started", "message": "It started again just before this. Stop it with task_cancel and its task id."}
    if not settled:
        return {"ok": False, "state": "failed", "message": "T3 didn't settle the thread" + (" in time" if rc == -1 else "")
                + ", so the restart still stands. treehouse tries again within 10 minutes if its work was taken over."}
    _note(home, w, "off", now, why=why)
    return {"ok": True, "state": "off", "message": f"\"{w['title']}\" won't restart by itself. Its thread is settled, nothing is deleted: "
                                                   "a new message there starts it again."}


# ---------- going on exactly once ----------

def _marker(key):
    return f"[treehouse-resume:{key}]"


def want(home, thread, now=None):
    """Remember that this work should go on after the reset. {"ok", "state", "message"}"""
    now = now or time.time()
    w = _look(home, thread, now)[0]
    if not w:
        return {"ok": False, "state": "none", "message": "No delegate that stopped on a usage limit has that id."}
    if w["plan"]:
        return {"ok": True, "state": "t3", "message": f"T3 restarts it by itself at {clock(w['plan'], now)}. Nothing to do."}
    key, kept = f"{w['thread']}:{w['run']}", []

    def put(s):
        old = _work(s).get(key) or {}
        if old.get("state") in ("sending", "sent", "unsure"):
            kept.append(old["state"])
        else:
            s["work"][key] = {**{k: w[k] for k in ("thread", "run", "task", "parent", "title", "instance", "model")}, "state": "wanted", "ts": int(now)}
    store(home)(put)
    if kept:
        return {"ok": kept[0] != "unsure", "state": kept[0], "message": "It was already told to go on." if kept[0] != "unsure" else
                "It may have been told to go on, but T3 didn't confirm it. Look in the thread before you write there."}
    p = paused(home, w["instance"], w["model"], now)
    return {"ok": True, "state": "wanted", "message": f"It goes on once the allowance is back, about {clock(p['until'], now)}." if p else
            "It goes on now, or as soon as there is room."}


def resume_due(home, now=None, t3=sbroutermoves._default_t3_exec, room=lambda: True):
    """Go on with the wanted work whose allowance is back. Any number of reset notices may call this at once: the claim under
    the lock and the marker in the message make it one message per piece of work. A timeout is never answered with a repeat.
    Returns [(thread, state)] for what changed."""
    now, out = now or time.time(), []
    for key, k in sorted((read_state(home).get("work") or {}).items()):
        if k.get("state") not in ("wanted", "sending") or k["state"] == "sending" and now - float(k.get("ts") or 0) < CLAIM_GONE:
            continue
        chk = sbroutermoves.thread_live_checks(home, k["thread"], k["run"], "", "", marker=_marker(key), now=now)
        done = None
        if chk.get("marker_found"):
            done = "sent"
        elif k["state"] == "sending":
            done = "unsure"
        elif chk.get("ok") and not chk["same_run"]:
            done = "moved-on"
        elif chk.get("error") in ("thread settled", "thread archived or deleted"):
            done = "off"
        if done:
            _note(home, k, done, now)
            out.append((k["thread"], done))
            continue
        if not chk.get("ok") or chk["pending_requests"] or chk["queued_or_active"] or chk["limit_recovery_armed"]:
            continue
        con = _open(home)
        try:
            w = next(iter(stopped(home, con, now, k["thread"])), None)
            sure, why = taken_over(home, con, w) if w else (False, "")
            known = w and (_worked(con, k["instance"], w["done"]) or _reading(home, k["instance"], w["done"], now)[0] == "free")
        finally:
            con.close()
        if not w:
            continue
        if sure:
            _note(home, k, "off", now, why=why)
            out.append((k["thread"], "off"))
            continue
        refresh(home, now)
        if paused(home, k["instance"], k["model"], now) or not room():
            continue

        def claim(s):
            work = _work(s)
            if (work.get(key) or {}).get("state") != "wanted":
                return False
            first = [x for x in work.values() if x.get("instance") == k["instance"] and x.get("state") in ("sending", "sent")
                     and now - float(x.get("ts") or 0) < ONE_AT_A_TIME]
            if first and not known:
                return False
            work[key].update(state="sending", ts=int(now))
            return True
        if not store(home)(claim):
            continue
        rc, _, _ = t3(["thread", "send", k["thread"], f"{GO_ON} {_marker(key)}"], timeout=30)
        state = "sent"
        if rc != 0:
            again = sbroutermoves.thread_live_checks(home, k["thread"], k["run"], "", "", marker=_marker(key), now=now)
            state = "sent" if again.get("marker_found") else "unsure" if rc == -1 else "wanted"
        _note(home, k, state, now)
        out.append((k["thread"], state))
    return out


# ---------- delegates on other machines ----------

def far_delegates(home, con, now):
    """Failed or cancelled delegates of this machine's threads that ran elsewhere: T3 there would restart them."""
    out = []
    for task, parent, status, pj, done in con.execute("""
            SELECT subagent_id, thread_id, status, payload_json, completed_at FROM orchestration_v2_projection_subagents
            WHERE origin = 'app_owned' AND child_thread_id IS NULL AND status IN ('failed', 'cancelled')
              AND json_type(payload_json, '$.remoteChild') = 'object' AND COALESCE(completed_at, updated_at) > ?""", (_iso(now - LOOK_BACK),)):
        p = json.loads(pj)
        far = p["remoteChild"]
        if p.get("result") and not LIMIT_TEXT.search(str(p["result"])):
            continue          # it failed for another reason, so T3 there plans nothing
        if not far.get("threadId") or status == "cancelled" and far.get("stoppedThere") is True:
            continue
        w = {"thread": far["threadId"], "run": far.get("runId") or "", "task": task, "parent": parent, "title": str(p.get("title") or "")[:80],
             "env": str(far.get("environmentId") or ""), "since": _ts(done), "instance": p.get("providerInstanceId") or "", "model": p.get("model") or ""}
        up = _parent(con, w)
        out.append({**w, "parent_gone": up["gone"], "parent_closed": up["closed"]})
    return out


class Far:
    """The other machines, one method per question, so the tests can replace them."""

    def __init__(self, sb, cfg, user, home):
        import sbplace
        self.world = sbplace.World(sb, cfg, user, home)

    def name(self, env):
        return (self.world.claims().get(env) or ("",))[0]

    def ask(self, name, *args):
        """`box paused ARGS --json` there; None when it doesn't answer."""
        import shlex

        import sbmulti
        import sbworkspace
        try:
            r = subprocess.run(["ssh", *sbmulti.SSH_OPTS, "-o", "ConnectTimeout=3", self.world.dest(name),
                                shlex.join([sbworkspace.BOX, "paused", *args, "--json"])],
                               capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL)
            d = json.loads(r.stdout)
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            return None
        return d if isinstance(d, dict) else None


def sweep(home, now=None, t3=sbroutermoves._default_t3_exec, far=None, room=lambda: True):
    """The pass every 10 minutes: look again, call off what was certainly taken over, go on with what is due."""
    now = now or time.time()
    out = {"off": [], "asked": [], "resumed": []}
    refresh(home, now)
    con = _open(home)
    if not con:
        return out
    try:
        here = [(w, taken_over(home, con, w)) for w in stopped(home, con, now) if w["plan"] and w["by_itself"]]
        there = [(w, taken_over(home, con, w)) for w in far_delegates(home, con, now)] if far else []
    finally:
        con.close()
    for w, (sure, why) in here:
        if sure:
            r = call_off(home, w["thread"], now, why, t3, only_automatic=True)
            out["off" if r["ok"] else "asked"].append(w["thread"])
    work, silent = read_state(home).get("work") or {}, set()
    for w, (sure, why) in there:
        if not sure or (work.get(f"{w['thread']}:{w['run']}") or {}).get("state") in FINAL:
            continue
        name = far.name(w["env"])
        r = far.ask(name, "cancel", w["thread"], "--automatic") if name and name not in silent else None
        if not r:
            silent.add(name)
        if r and r.get("state") in FINAL:
            _note(home, w, r["state"], now, on=name, why=why)
            out["off" if r["state"] in ("off", "none") else "asked"].append(w["thread"])
        else:                 # no answer: asked again next time, and shown until then
            _note(home, w, "far", now, on=name, why=why)
            out["asked"].append(w["thread"])
    out["resumed"] = resume_due(home, now, t3, room)
    return out


# ---------- what people and agents see ----------

def overview(home, now=None, far=None):
    """{"pauses", "restarts", "again", "held", "stopped", "far", "wanted"}: everything `box paused` shows."""
    now = now or time.time()
    pauses, d = refresh(home, now), {"restarts": [], "again": [], "held": [], "stopped": [], "far": []}
    work = read_state(home).get("work") or {}
    con = _open(home)
    if con:
        try:
            for w in stopped(home, con, now):
                sure, why = taken_over(home, con, w)
                w = {k: w[k] for k in ("thread", "task", "parent", "title", "instance", "model", "reset", "plan", "by_itself")}
                if w["plan"] or not sure:
                    d["restarts" if w["plan"] else "stopped"].append({**w, "taken_over": why, "sure": sure})
            d["held"] = [{k: w[k] for k in ("thread", "task", "parent", "title", "instance", "model", "asked", "until", "why")}
                         for w in never_started(home, con, now, pauses)]
            d["again"] = [{k: w[k] for k in ("thread", "task", "parent", "title", "why")} for w in again(home, con, now)]
            others = [w for w in far_delegates(home, con, now)
                      if (work.get(f"{w['thread']}:{w['run']}") or {}).get("state") not in ("off", "none")] if far else []
        finally:
            con.close()
        names, said = {w["env"]: far.name(w["env"]) for w in others}, {}

        def ask(n):
            said[n] = far.ask(n, "--here")
        ts = [threading.Thread(target=ask, args=(n,), daemon=True) for n in {n for n in names.values() if n}]
        for t in ts:
            t.start()
        for t in ts:
            t.join(50)
        for w in others:
            name = names[w["env"]] or "another machine"
            ans = said.get(name)
            hit = next((x for x in (ans or {}).get("restarts") or () if x.get("thread") == w["thread"]), None)
            if hit or ans is None:
                d["far"].append({"thread": w["thread"], "task": w["task"], "parent": w["parent"], "title": w["title"], "on": name,
                                 "plan": hit["plan"] if hit else 0, "answers": ans is not None})
    d["again"] += [{**{k: w.get(k) or "" for k in ("thread", "task", "parent", "title", "why")}, "on": w.get("on") or ""}
                   for w in work.values() if w.get("state") == "started" and w.get("on") and now - float(w.get("ts") or 0) < 86400]
    return {**d, "pauses": pauses, "wanted": [w for w in work.values() if w.get("state") in ("wanted", "unsure")]}


def overview_text(d, now=None):
    now = now or time.time()
    out = []
    for p in d["pauses"]:
        out.append(f"{p['label']}{' with ' + p['model'] if p['scope'] == 'model' and p['model'] else ''}: used up"
                   + (f", no time given; treehouse looks again at {clock(p['until'], now)}" if p["guess"] else f" until about {clock(p['until'], now)}"))
    for w in d["held"]:
        out.append(f"Not started: \"{w['title']}\" waits in T3 until about {clock(w['until'], now)}, because {w['why']}. To go on now: task_cancel it "
                   "and start it on another provider, or do it yourself.")
    for w in d["again"]:
        out.append(f"Runs again{' on ' + w['on'] if w.get('on') else ''}, although {w['why']}: \"{w['title']}\". Stop it: task_cancel {w['task']}")
    for w in d["restarts"]:
        out.append(f"Restarts by itself {'at ' + clock(w['plan'], now) if w['plan'] > now else 'any moment now'}: \"{w['title']}\""
                   + (f" ({w['taken_over']})" if w["taken_over"] else "") + f". Not wanted any more: box paused cancel {w['thread']}")
    for w in d["far"]:
        out.append(f"On {w['on']}: \"{w['title']}\" " + (f"restarts by itself at {clock(w['plan'], now)}." if w["plan"] else
                   "failed, and that machine doesn't answer, so it may still restart there.") + f" Not wanted any more: box paused cancel {w['thread']}")
    wanted = {w["thread"]: w["state"] for w in d["wanted"]}
    for w in d["stopped"]:
        out.append(f"Stopped by a limit: \"{w['title']}\". " + (
            "It goes on after the reset." if wanted.get(w["thread"]) == "wanted" else
            "It may have been told to go on, but T3 didn't confirm it: look in the thread first." if wanted.get(w["thread"]) == "unsure" else
            f"Nothing restarts it. Go on after the reset: box paused resume {w['thread']}"))
    return "\n".join(out) or "No usage limit holds anything up."


def status_line(home, now=None):
    """One line for `box status`, "" when nothing waits. This machine only, and never an error."""
    now = now or time.time()
    try:
        d = overview(home, now)
    except Exception:  # noqa: BLE001 - one line less, never a broken status
        return ""
    parts = [f"{len(d[k])} {words}" for k, words in (("held", "not started"), ("restarts", "restarting by themselves"),
                                                     ("again", "running again although others have the work")) if d[k]]
    times = [w["until"] for w in d["held"]] + [w["plan"] for w in d["restarts"]]
    return (f"Delegates stopped by a usage limit: {', '.join(parts)}" + (f", the next about {clock(max(now, min(times)), now)}" if times else "")
            + " (box paused)") if parts else ""


def start_note(home, thread, instance, model="", now=None):
    """What the placement hook adds to its answer when `thread` starts a delegate on `instance`: that T3 would hold it, and
    which earlier delegates of this thread restart by themselves (starting a new one is when work is taken over). "" is usual."""
    now, out = now or time.time(), []
    try:
        con = _open(home)
        if not con:
            return ""
        try:
            pauses = find_pauses(home, con, now)
            h = held(home, con, instance, now, pauses) if instance else None
            mine = [w for w in stopped(home, con, now) if w["plan"] and w["parent"] == thread and not taken_over(home, con, w)[0]] if thread else []
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - the hook's answer goes out without it
        return ""
    if h:
        out.append(f"T3 may hold this delegate at \"starting\" until about {clock(h['until'], now)}, because {h['why']}. "
                   + ("It has no room for this model. " if paused_in(pauses, instance, model, now) else "")
                   + "If it hasn't started after two minutes, task_cancel it and give the work to another provider or do it yourself. "
                     "`box paused` lists what waits.")
    for w in mine[:3]:
        out.append(f"Your earlier delegate \"{w['title']}\" restarts by itself at {clock(w['plan'], now)}. "
                   f"If this start replaces it, call that off: `box paused cancel {w['thread']}`.")
    return " ".join(out)


def _find(home, ref, now):
    """(thread id, machine's environment id or "", error) for what somebody typed: a thread or task id, or a clear part of one."""
    con = _open(home)
    if not con:
        return "", "", "T3 has no delegates here."
    try:
        rows = {(w["thread"], ""): w for w in stopped(home, con, now)}
        rows.update({(w["thread"], w["env"]): w for w in far_delegates(home, con, now)})
        known = con.execute("SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?", (ref,)).fetchone()
    finally:
        con.close()
    hit = [k for k, w in rows.items() if ref in (w["thread"], w["task"])] or \
          [k for k, w in rows.items() if len(ref) >= 6 and (ref in w["thread"] or ref in w["task"])]
    if len(hit) > 1:
        return "", "", "That fits more than one delegate. Give the whole id."
    return (*hit[0], "") if hit else (ref, "", "") if known else ("", "", "No delegate that stopped on a usage limit has that id.")


def add_parsers(s, sb, cfg, user, home):
    """The argparse hook lib/sbboxcli.py calls."""
    def run(a):
        now, far = time.time(), None if a.here else Far(sb, cfg, user, home)
        if a.op == "list":
            d = overview(home, now, far)
            print(json.dumps(d) if a.json else overview_text(d, now))
            return
        thread, env, err = _find(home, a.id or "", now) if a.id else ("", "", f"Which one? box paused {a.op} ID (box paused lists them).")
        if err:
            r = {"ok": False, "state": "none", "message": err}
        elif env and a.op == "resume":
            r = {"ok": False, "state": "far", "message": f"It ran on {far.name(env) if far else 'another machine'}. Run the same command there."}
        elif env:
            name = far.name(env) if far else ""
            r = far.ask(name, "cancel", thread) if name else None
            r = r or {"ok": False, "state": "far", "message": f"{name or 'That machine'} doesn't answer, so the restart there still stands. Try again later."}
        elif a.op == "cancel":
            r = call_off(home, thread, now, "called off", only_automatic=a.automatic)
        else:
            r = want(home, thread, now)
            if r["state"] == "wanted":
                resume_due(home, now)
        print(json.dumps(r) if a.json else r["message"])
        if not r["ok"]:
            sys.exit(1)
    x = s.add_parser("paused", help="delegates that wait for a usage limit or restart after it: list, cancel ID, resume ID")
    x.add_argument("op", nargs="?", default="list", choices=("list", "cancel", "resume"))
    x.add_argument("id", nargs="?", help="the delegate's thread id or task id")
    x.add_argument("--here", action="store_true", help="only this machine")
    x.add_argument("--automatic", action="store_true", help="cancel: leave a restart alone that somebody asked for in the thread")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=run)
