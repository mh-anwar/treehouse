"""Thread successor: watch failed T3 threads and safely continue them on another subscription (docs/router.md).

Two modes:
  - report-only (default): detects failed threads (dead account / long usage limit) and records plain notices.
  - same-thread switch (off by default: `box router successor on`): switches the thread's provider instance via
    `t3 thread configure` and sends one guarded continuation message, with strict safety invariants:
      * short limits (< 20 min) are left to T3's own auto-resume;
      * queued, held, running, or waiting-for-answer threads: switch at most, send nothing, notify the person;
      * live delegates in the same checkout: wait until they finish;
      * re-check T3's DB directly before sending; embed unique marker `treehouse-continue:<thread>:<run>`;
      * timed-out sends are checked by marker lookup, never blindly repeated;
      * same company's other sign-in first, then same tier; never move a plan-mode thread to an incompatible driver;
      * max 3 moves per thread in 24 h; max 5 moves per minute per T3; durable fsync JSONL journal.

Stdlib only.
"""

import calendar
import fcntl
import json
import os
import sqlite3
import subprocess
import time
import urllib.parse

import sbrouter
import sbrouterusage

JOURNAL_REL = os.path.join(".sharedbox", "router-moves.jsonl")
REPORTS_REL = os.path.join(".sharedbox", "router-reports.json")
SHORT_LIMIT_S = 20 * 60    # limits under 20 min are left to T3's own retry
GRACE_S = 120              # 2 min grace before acting on a long usage limit
RETRY_GUARD_S = 120        # if T3's retry is due within 2 min, leave it to T3
ACTIVE_WINDOW_S = 86400    # ignore threads inactive for more than 24 h
MAX_MOVES_24H = 3          # per-thread cap in 24 hours
MAX_MOVES_MIN = 5          # per-T3 rate cap per minute
MIN_MIGRATION_ID = 100
ACTIVE_RUN_STATUSES = ("running", "starting", "queued", "pending", "waiting")
DEAD_PHRASES = ("plan has ended", "payment is past due", "past due", "subscription ended",
                "billing", "could not authenticate", "unauthorized", "revoked", "account suspended")


def _iso_ts(v):
    if isinstance(v, (int, float)):
        return float(v / 1000.0 if v > 1e12 else v)
    if not v:
        return 0.0
    try:
        return float(calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


def classify_failure(failure, now):
    """Classify a T3 error item's `failure` dict.

    Returns {"action": "wait_t3"|"long_limit"|"dead_account"|"ignore", "status": int, "reset_at": int, "reason": str}.
    """
    if not isinstance(failure, dict):
        return {"action": "ignore", "status": 0, "reset_at": 0, "reason": ""}
    cls = str(failure.get("class") or "").lower()
    code = str(failure.get("code") or "").lower()
    msg = str(failure.get("message") or "")
    mlow = msg.lower()
    reset_at = int(_iso_ts(failure.get("resetAt")))

    if cls == "transport_error" or "529" in code or any(f"_{s}" in code for s in ("500", "502", "503", "504")):
        return {"action": "ignore", "status": 529 if "529" in code else 500, "reset_at": 0, "reason": msg[:160]}

    if cls == "usage_limit" or code in ("api_error_429", "usagelimitexceeded"):
        if reset_at > now and (reset_at - now) < SHORT_LIMIT_S:
            return {"action": "wait_t3", "status": 429, "reset_at": reset_at, "reason": "short usage limit"}
        return {"action": "long_limit", "status": 429, "reset_at": reset_at,
                "reason": msg[:160] or "usage limit reached"}

    if "401" in code or "402" in code or ("403" in code and any(p in mlow for p in DEAD_PHRASES)) or (
            cls == "provider_error" and any(p in mlow for p in DEAD_PHRASES)):
        status = 401 if "401" in code else 402 if "402" in code else 403
        return {"action": "dead_account", "status": status, "reset_at": reset_at,
                "reason": msg[:160] or "plan ended or account unavailable"}

    return {"action": "ignore", "status": 0, "reset_at": 0, "reason": msg[:160]}


# ---------- durable JSONL journal ----------

def journal_path(home):
    return os.path.join(home, JOURNAL_REL)


def read_journal(home):
    path = journal_path(home)
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
            if isinstance(d, dict):
                out.append(d)
        except ValueError:
            continue
    return out


def append_journal(home, entry):
    """Append one durable fsynced JSONL record to router-moves.jsonl."""
    path = journal_path(home)
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
    finally:
        try:
            dfd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass


def move_key(thread_id, run_id):
    return f"{thread_id}:{run_id}"


def marker_for(key):
    return f"[treehouse-continue:{key}]"


def continuation_text(from_label, to_label, reason, key):
    return (f"treehouse moved this thread from {from_label} to {to_label} ({reason}). "
            "Continue the work. First check `git status`, the branch, and any running delegates: the last turn "
            "stopped in the middle, so a step may be half done. Do not start delegates again that are still running. "
            "If the summary lacks detail, read this thread's earlier messages. If newer messages already say what to "
            f"do, follow those. {marker_for(key)}")


# ---------- read-only T3 database inspection ----------

def db_path(home):
    return os.path.join(sbrouterusage.t3_base(home), "statev2.sqlite")


def _open_ro(path):
    return sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=1.0)


def check_schema(con):
    try:
        row = con.execute("SELECT MAX(migration_id) FROM effect_sql_migrations").fetchone()
        return row is not None and int(row[0] or 0) >= MIN_MIGRATION_ID
    except sqlite3.Error:
        return False


def scan_failed_threads(home, now=None):
    """Read T3's DB read-only and return failed threads whose latest run failed within ACTIVE_WINDOW_S.
    Returns (ok, items, err)."""
    now = now or time.time()
    path = db_path(home)
    if not os.path.exists(path):
        return True, [], ""
    try:
        con = _open_ro(path)
    except sqlite3.Error as ex:
        return False, [], str(ex)
    try:
        if not check_schema(con):
            return False, [], "unknown T3 database schema"
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - ACTIVE_WINDOW_S))
        # Latest run per thread that is active within the last 24h and failed
        rows = con.execute("""
            SELECT t.thread_id, t.title, t.project_id, t.interaction_mode, t.runtime_mode,
                   t.archived_at, t.deleted_at, t.payload_json,
                   r.run_id, r.ordinal, r.status, r.completed_at, r.provider_instance_id, r.payload_json
            FROM orchestration_v2_projection_threads t
            JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id
            WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
              AND r.ordinal = (SELECT MAX(ordinal) FROM orchestration_v2_projection_runs r2 WHERE r2.thread_id = t.thread_id)
              AND r.status = 'failed'
              AND COALESCE(r.completed_at, r.requested_at) > ?
            ORDER BY COALESCE(r.completed_at, r.requested_at) DESC
            LIMIT 50
        """, (cutoff,)).fetchall()
        items = []
        for row in rows:
            tid, title, pid, imode, rmode, _arch, _del, tjson, rid, ordinal, _st, comp_at, prov_id, rjson = row
            td = json.loads(tjson) if tjson else {}
            rd = json.loads(rjson) if rjson else {}
            if td.get("settledAt") or td.get("parentThreadId"):
                continue  # skip settled threads and delegate children in v1
            err_row = con.execute(
                "SELECT payload_json FROM orchestration_v2_projection_turn_items "
                "WHERE thread_id = ? AND run_id = ? AND type = 'error' ORDER BY ordinal DESC LIMIT 1",
                (tid, rid),
            ).fetchone()
            err_doc = json.loads(err_row[0]) if err_row and err_row[0] else {}
            failure = err_doc.get("failure") if isinstance(err_doc, dict) else None
            cls = classify_failure(failure, now)
            if cls["action"] == "ignore":
                continue
            items.append({
                "thread_id": tid, "title": str(title or "")[:120], "project_id": str(pid or ""),
                "worktree": str(td.get("worktreePath") or ""), "interaction_mode": str(imode or "default"),
                "runtime_mode": str(rmode or "default"), "run_id": rid, "ordinal": int(ordinal or 0),
                "completed_at": _iso_ts(comp_at),
                "provider": str(prov_id or rd.get("providerInstanceId") or ""),
                "model": str(((rd.get("modelSelection") or td.get("modelSelection") or {}).get("model")) or ""),
                "classification": cls,
            })
        return True, items, ""
    except sqlite3.Error as ex:
        return False, [], str(ex)
    finally:
        con.close()


def thread_live_checks(home, thread_id, expected_run_id, worktree, project_id, marker=""):
    """Re-inspect T3's DB directly before acting. Returns dict of safety flags."""
    path = db_path(home)
    if not os.path.exists(path):
        return {"ok": False, "error": "database missing"}
    try:
        con = _open_ro(path)
    except sqlite3.Error as ex:
        return {"ok": False, "error": str(ex)}
    try:
        trow = con.execute(
            "SELECT archived_at, deleted_at, payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if not trow or trow[0] or trow[1]:
            return {"ok": False, "error": "thread archived or deleted"}
        td = json.loads(trow[2]) if trow[2] else {}
        if td.get("settledAt"):
            return {"ok": False, "error": "thread settled"}
        latest = con.execute(
            "SELECT run_id, status FROM orchestration_v2_projection_runs WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        latest_run = latest[0] if latest else ""
        latest_status = latest[1] if latest else ""
        # Open approvals / questions
        pending_req = con.execute(
            "SELECT COUNT(*) FROM orchestration_v2_projection_runtime_requests "
            "WHERE thread_id = ? AND resolved_at IS NULL AND status NOT IN ('resolved', 'completed', 'cancelled', 'expired')",
            (thread_id,),
        ).fetchone()[0]
        # Queued / held / active runs
        statuses = ", ".join(f"'{s}'" for s in ACTIVE_RUN_STATUSES)
        queued_or_active = con.execute(
            f"SELECT COUNT(*) FROM orchestration_v2_projection_runs WHERE thread_id = ? "
            f"AND (status IN ({statuses}) OR status = 'held')",
            (thread_id,),
        ).fetchone()[0]
        # Live delegates sharing the same checkout/worktree
        live_delegates = 0
        if worktree or project_id:
            drows = con.execute(
                f"SELECT t.thread_id, t.payload_json FROM orchestration_v2_projection_threads t "
                f"JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id "
                f"WHERE t.thread_id != ? AND r.status IN ({statuses}) AND r.completed_at IS NULL",
                (thread_id,),
            ).fetchall()
            for _dtid, dp in drows:
                dd = json.loads(dp) if dp else {}
                if worktree and dd.get("worktreePath") == worktree:
                    live_delegates += 1
                elif not worktree and project_id and dd.get("projectId") == project_id and dd.get("parentThreadId") == thread_id:
                    live_delegates += 1
        marker_found = False
        if marker:
            mrow = con.execute(
                "SELECT COUNT(*) FROM projection_thread_messages WHERE thread_id = ? AND instr(text, ?) > 0",
                (thread_id, marker),
            ).fetchone()
            marker_found = bool(mrow and mrow[0])
        return {
            "ok": True,
            "same_run": latest_run == expected_run_id,
            "latest_run": latest_run,
            "latest_status": latest_status,
            "pending_requests": int(pending_req or 0),
            "queued_or_active": int(queued_or_active or 0),
            "live_delegates": live_delegates,
            "marker_found": marker_found,
        }
    except sqlite3.Error as ex:
        return {"ok": False, "error": str(ex)}
    finally:
        con.close()


# ---------- target choice & move protocol ----------

def choose_target(item, router_state, now, table=None, tried=()):
    """Choose a replacement (provider_instance_id, model) for a failed thread.

    Prefers another sign-in of the same company/driver first, then a compatible model in the same tier.
    Never moves a plan-mode thread to a provider that doesn't support plan mode.
    """
    table = table or sbrouter.load_model_table()
    subs = router_state.get("subs") or {}
    starts = router_state.get("starts") or {}
    cur_prov = item["provider"]
    cur_model = item["model"]
    cur_sub = subs.get(cur_prov) or {}
    cur_driver = cur_sub.get("driver") or ""
    plan_mode = item.get("interaction_mode") == "plan"
    excluded = {cur_prov, *tried}

    # 1. Same company's other sign-in first (keeps exact model and harness)
    same_driver = [s for sid, s in subs.items()
                   if sid not in excluded and cur_driver and s.get("driver") == cur_driver]
    if same_driver:
        pick = sbrouter.choose(same_driver, now, model=cur_model, starts_by_sub=starts)
        if pick:
            return pick["id"], cur_model, pick["label"], pick["why"]

    # 2. Compatible same-tier model on another provider
    fams = sbrouter.compatible_models(cur_model, table, plan_mode=plan_mode)
    models_map = (table or {}).get("models") or {}
    allowed_drivers = {models_map[f]["provider"] for f in fams if f in models_map}
    if plan_mode:
        allowed_drivers = {d for d in allowed_drivers
                           if any(v.get("provider") == d and v.get("plan_mode") for v in models_map.values())}
    other = [s for sid, s in subs.items()
             if sid not in excluded and (not allowed_drivers or s.get("driver") in allowed_drivers)]
    if other:
        pick = sbrouter.choose(other, now, starts_by_sub=starts)
        if pick:
            target_driver = (subs.get(pick["id"]) or {}).get("driver") or ""
            target_model = next((f for f in fams if (models_map.get(f) or {}).get("provider") == target_driver), cur_model)
            return pick["id"], target_model, pick["label"], pick["why"]
    return "", "", "", ""


def _default_t3_exec(args, timeout=30):
    try:
        r = subprocess.run(["t3", *args, "--json"], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        try:
            data = json.loads(r.stdout) if r.stdout.strip() else {}
        except ValueError:
            data = {}
        return r.returncode, data, (r.stderr or r.stdout or "").strip()[:240]
    except subprocess.TimeoutExpired:
        return -1, {"timeout": True}, "TimeoutExpired"
    except OSError as ex:
        return 1, {}, str(ex)


def move_thread(home, item, router_state, now, t3_exec=_default_t3_exec, check_fn=thread_live_checks,
                active=False, table=None):
    """Execute one step of the thread-successor protocol for `item`.

    When active=False (default), only records a plain-English report and never touches T3.
    When active=True, follows the durable intent -> check -> configure -> check -> send -> done protocol.
    """
    tid, rid = item["thread_id"], item["run_id"]
    key = move_key(tid, rid)
    cls = item["classification"]
    journal = read_journal(home)
    for e in reversed(journal):
        if e.get("key") == key and e.get("state") in ("done", "dropped", "switched_only_held"):
            return {"action": "already_handled", "key": key, "state": e["state"]}

    # Wait for grace on long limits (dead accounts act immediately)
    if cls["action"] == "long_limit" and item["completed_at"] and now - item["completed_at"] < GRACE_S:
        return {"action": "grace_wait", "key": key}

    # Check if T3's retry is about to fire within 2 min
    if cls["reset_at"] and 0 < cls["reset_at"] - now < RETRY_GUARD_S:
        return {"action": "retry_imminent", "key": key}

    # Per-thread 24 h cap and per-T3 1-min cap
    recent_thread_moves = [e for e in journal if e.get("thread_id") == tid and e.get("state") == "done"
                           and now - float(e.get("ts") or 0) < ACTIVE_WINDOW_S]
    if len(recent_thread_moves) >= MAX_MOVES_24H:
        return {"action": "cap_reached", "key": key, "reason": f"already moved {MAX_MOVES_24H} times in 24 h"}
    recent_all_moves = [e for e in journal if e.get("state") == "done" and now - float(e.get("ts") or 0) < 60]
    if len(recent_all_moves) >= MAX_MOVES_MIN:
        return {"action": "rate_capped", "key": key}

    if not active:
        why = ("This thread stopped because the plan has ended or payment is past due."
               if cls["action"] == "dead_account" else "This thread stopped because its subscription hit a long limit.")
        return {"action": "reported", "key": key, "thread_id": tid, "title": item["title"],
                "provider": item["provider"], "message": why}

    tried = [e.get("target_provider") for e in recent_thread_moves if e.get("target_provider")]
    target_prov, target_model, target_label, why = choose_target(item, router_state, now, table=table, tried=tried)
    if not target_prov:
        return {"action": "no_target", "key": key, "reason": "no healthy replacement subscription"}

    marker = marker_for(key)
    # Crash recovery: if a prior intent already sent our marker, finish as done without resending!
    prior_intent = any(e.get("key") == key and e.get("state") == "intent" for e in journal)
    chk = check_fn(home, tid, rid, item["worktree"], item["project_id"], marker=marker)
    if not chk.get("ok"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "dropped", "reason": chk.get("error") or "check failed"})
        return {"action": "dropped", "key": key, "reason": chk.get("error")}
    if chk.get("marker_found"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "done", "target_provider": target_prov, "reason": "marker already present"})
        return {"action": "done", "key": key, "recovered": True}
    if not chk.get("same_run"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "dropped", "reason": "a newer run already started"})
        return {"action": "dropped", "key": key, "reason": "newer run already started"}
    if chk.get("live_delegates"):
        return {"action": "wait_delegates", "key": key, "reason": "live delegates still running in checkout"}
    if chk.get("pending_requests"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "dropped", "reason": "waiting for user answer"})
        return {"action": "dropped", "key": key, "reason": "waiting for user answer"}

    # Step 3: durable intent before mutating T3
    if not prior_intent:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "intent", "from_provider": item["provider"],
                              "target_provider": target_prov, "target_model": target_model})

    # Step 5: switch provider instance (T3 refuses if a turn is active -> dropped)
    cfg_args = ["thread", "configure", tid, "--provider", target_prov, "--model", target_model or item["model"]]
    rc, _data, err = t3_exec(cfg_args, timeout=30)
    if rc != 0:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "dropped", "reason": f"configure refused: {err}"})
        return {"action": "dropped", "key": key, "reason": err}

    # Step 6: re-check DB directly before sending!
    chk2 = check_fn(home, tid, rid, item["worktree"], item["project_id"], marker=marker)
    if not chk2.get("ok") or chk2.get("marker_found") or not chk2.get("same_run"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "done", "target_provider": target_prov,
                              "reason": "new run already started on target"})
        return {"action": "done", "key": key, "sent": False}
    if chk2.get("queued_or_active") or chk2.get("pending_requests"):
        # Held/queued messages or question opened: switch at most, send NOTHING, tell the person!
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "switched_only_held", "target_provider": target_prov,
                              "reason": "queued or held messages present; switched provider only"})
        return {"action": "switched_only_held", "key": key, "target_provider": target_prov, "sent": False}

    # Step 7: send guarded continuation message
    from_label = ((router_state.get("subs") or {}).get(item["provider"]) or {}).get("label") or item["provider"]
    msg = continuation_text(from_label, target_label, cls["reason"], key)
    rc2, _data2, err2 = t3_exec(["thread", "send", tid, msg], timeout=30)
    if rc2 == -1:
        # Timed out: DO NOT repeat blindly; next tick checks marker_found before acting.
        return {"action": "uncertain_timeout", "key": key, "target_provider": target_prov}
    if rc2 != 0:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                              "state": "dropped", "reason": f"send failed: {err2}"})
        return {"action": "dropped", "key": key, "reason": err2}

    # Step 8: durable done
    append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "run_id": rid,
                          "state": "done", "from_provider": item["provider"],
                          "target_provider": target_prov, "target_model": target_model, "why": why})
    sbrouterusage.append_decision(home, {"ts": int(now), "thread": tid, "title": item["title"],
                                         "sub": target_prov, "label": target_label,
                                         "why": f"continued from {from_label}: {cls['reason']}"})
    return {"action": "done", "key": key, "target_provider": target_prov, "target_model": target_model, "sent": True}


def tick(home, cfg, now=None, t3_exec=_default_t3_exec):
    """Single-instance locked background pass: scan failed threads, update dead accounts, report or switch."""
    now = now or time.time()
    lock_path = journal_path(home) + ".lock"
    os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
    import sbcommon as sb
    with os.fdopen(sb.open_lock(lock_path), "r+") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"ok": True, "skipped": "locked", "reports": [], "moves": []}
        ok, items, err = scan_failed_threads(home, now)
        if not ok:
            return {"ok": False, "error": err, "reports": [], "moves": []}
        st = sbrouterusage.read_state(home)
        changed_state = False
        for it in items:
            prov = it["provider"]
            cls = it["classification"]
            if prov and prov in (st.get("subs") or {}):
                if cls["action"] == "dead_account":
                    st["subs"][prov] = sbrouter.record_refusal(
                        st["subs"][prov], cls["status"], now, scope="account", reason=cls["reason"])
                    changed_state = True
                elif cls["action"] == "long_limit":
                    st["subs"][prov] = sbrouter.record_refusal(
                        st["subs"][prov], 429, now, model=it["model"], reset_at=cls["reset_at"],
                        scope="model", reason=cls["reason"], weekly=True)
                    changed_state = True
        if changed_state:
            sbrouterusage.save_state(home, st)
        active = sbrouterusage.successor_enabled(cfg, home)
        results = [move_thread(home, it, st, now, t3_exec=t3_exec, active=active) for it in items]
        reports = [r for r in results if r.get("action") == "reported"]
        if reports:
            rep_path = os.path.join(home, REPORTS_REL)
            os.makedirs(os.path.dirname(rep_path), mode=0o700, exist_ok=True)
            import sbcommon as sb
            sb.write_json(rep_path, {"ts": int(now), "reports": reports[-50:]}, mode=0o600)
        return {"ok": True, "active": active, "found": len(items), "results": results}


def manual_continue(home, cfg, thread_id, new_thread=False, t3_exec=_default_t3_exec, now=None):
    """Explicit owner/user action (`box router continue THREAD [--new-thread]`)."""
    now = now or time.time()
    st = sbrouterusage.read_state(home)
    item = {"thread_id": thread_id, "title": thread_id, "project_id": "", "worktree": "",
            "interaction_mode": "default", "runtime_mode": "default", "run_id": f"manual-{int(now)}",
            "ordinal": 0, "completed_at": now, "provider": "", "model": "",
            "classification": {"action": "dead_account", "status": 0, "reset_at": 0, "reason": "manual continue"}}
    target_prov, target_model, target_label, why = choose_target(item, st, now)
    if not target_prov:
        return {"ok": False, "error": "No healthy subscription is available to continue this thread."}
    if new_thread:
        prompt = f"Continue work from thread {thread_id} (/pickup). First inspect its history and git status."
        args = ["thread", "start", "--provider", target_prov]
        if target_model:
            args += ["--model", target_model]
        args += [".", prompt]
        rc, data, err = t3_exec(args, timeout=60)
        if rc != 0:
            return {"ok": False, "error": f"Could not start a new thread: {err}"}
        return {"ok": True, "mode": "new_thread", "thread_id": data.get("threadId") or "",
                "provider": target_prov, "label": target_label,
                "message": f"Started a new thread on {target_label} to continue {thread_id}."}
    cfg_args = ["thread", "configure", thread_id, "--provider", target_prov]
    if target_model:
        cfg_args += ["--model", target_model]
    rc, _, err = t3_exec(cfg_args, timeout=30)
    if rc != 0:
        return {"ok": False, "error": f"Could not switch {thread_id}: {err}"}
    return {"ok": True, "mode": "same_thread", "thread_id": thread_id, "provider": target_prov,
            "label": target_label, "why": why,
            "message": f"Switched {thread_id} to {target_label}. Send a message there to continue."}
