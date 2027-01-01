"""Thread successor: watch failed T3 threads and safely continue them on another subscription (docs/router.md).

Two modes when enabled (`box router successor on`):
  - pickup (default): starts a lean new thread on the replacement subscription via `t3 thread start` with a compact
    `/pickup` brief (never dumping raw conversation history or destroying prompt caches on the target subscription);
  - same_thread (optional): switches the thread's provider instance via `t3 thread configure` and sends one guarded
    continuation message (T3 builds a bounded handoff summary; queued/held threads are switched only, never sent to).

Report-only by default (`ROUTER_SUCCESSOR=off`). Never spawns headless `claude -p` or pay-per-token API-key instances:
only verified flat-rate subscription instances configured in T3 are eligible.

Safety invariants:
  * short limits (< 20 min) are left to T3's own auto-resume (preserves prompt cache);
  * live delegates in the same checkout: wait until they finish;
  * re-check T3's DB directly before mutating/sending; embed unique marker `[treehouse-continue:<thread>:<run>]`;
  * timed-out calls are checked by global marker lookup across T3 messages, never blindly repeated;
  * same company's other sign-in first, then compatible same-tier model; never move a plan-mode thread to an
    incompatible driver; never route to pay-per-token API keys;
  * max 3 moves per thread chain in 24 h; max 5 moves per minute per T3; durable fsync JSONL journal.

Stdlib only.
"""

import calendar
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.parse

import sbrouter
import sbrouterusage

JOURNAL_REL = os.path.join(".sharedbox", "router-moves.jsonl")
REPORTS_REL = os.path.join(".sharedbox", "router-reports.json")
NO_RESET_S = 3600          # start an unknown limit at the refusal, not when the router next wakes
SHORT_LIMIT_S = 20 * 60    # limits under 20 min are left to T3's own retry
GRACE_S = 120              # 2 min grace before acting on a long usage limit
RETRY_GUARD_S = 120        # if T3's retry is due within 2 min, leave it to T3
ACTIVE_WINDOW_S = 86400    # ignore threads inactive for more than 24 h
MAX_MOVES_24H = 3          # per-thread cap in 24 hours
MAX_MOVES_MIN = 5          # per-T3 rate cap per minute
MIN_MIGRATION_ID = 100
ACTIVE_RUN_STATUSES = ("preparing", "running", "starting", "queued", "pending", "waiting")
DEAD_PHRASES = ("plan has ended", "payment is past due", "past due", "subscription ended",
                "billing", "could not authenticate", "unauthorized", "revoked", "account suspended")
QUOTA_PHRASES = ("usage limit", "quota for this period", "reached your", "rate limit exceeded",
                 "weekly limit", "5-hour", "5 hour", "out of usage", "resource_exhausted", "quota_exceeded")
MODEL_SCOPED_PHRASES = ("third-party", "switch to gemini", "model_quota_exceeded")
# A provider may prefix an account-wide refusal with the selected model.
# Narrow only when the limit itself names the model.
MODEL_LIMIT = re.compile(r"\b(?:opus|sonnet|haiku|fable)(?:[ -]\d+(?:[.-]\d+)*)? (?:usage |rate )?limit\b"
                         r"|\bcredentials for model ", re.I)


def _iso_ts(v):
    if isinstance(v, (int, float)):
        return float(v / 1000.0 if v > 1e12 else v)
    if not v:
        return 0.0
    try:
        return float(calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


def classify_failure(failure, now, driver="", failed_at=0):
    """Classify a T3 error item's `failure` dict.

    Returns {"action": "wait_t3"|"long_limit"|"dead_account"|"ignore", "status": int,
             "reset_at": int, "scope": "account"|"model", "reason": str}.
    """
    if not isinstance(failure, dict):
        return {"action": "ignore", "status": 0, "reset_at": 0, "scope": "account", "reason": ""}
    cls = str(failure.get("class") or "").lower()
    code = str(failure.get("code") or "").lower()
    msg = str(failure.get("message") or "")
    mlow = msg.lower()
    reset_at = int(_iso_ts(failure.get("resetAt")))
    is_model_scoped = driver == "antigravity" or MODEL_LIMIT.search(msg) or any(p in mlow or p in code for p in MODEL_SCOPED_PHRASES)
    scope = "model" if is_model_scoped else "account"

    if cls == "transport_error" or "529" in code or any(f"_{s}" in code for s in ("500", "502", "503", "504")):
        return {"action": "ignore", "status": 529 if "529" in code else 500, "reset_at": 0,
                "scope": scope, "reason": msg[:160]}

    is_quota = (cls == "usage_limit"
                or code in ("api_error_429", "usagelimitexceeded", "resource_exhausted", "quota_exceeded", "model_quota_exceeded")
                or any(p in mlow for p in QUOTA_PHRASES))
    if is_quota:
        # Transient RPM/TPM 429 with no reset timestamp and no explicit quota exhaustion phrase: let T3 retry first
        if reset_at == 0 and cls != "usage_limit" and not any(p in mlow for p in QUOTA_PHRASES):
            return {"action": "wait_t3", "status": 429, "reset_at": 0, "scope": scope,
                    "reason": "transient rate limit"}
        inferred = not reset_at and bool(failed_at)
        if inferred:
            reset_at = int(failed_at + NO_RESET_S)
        if reset_at and reset_at <= now:
            return {"action": "ignore", "status": 429, "reset_at": reset_at, "scope": scope,
                    "reason": "usage limit already expired"}
        if reset_at and reset_at - now < SHORT_LIMIT_S:
            return {"action": "wait_t3", "status": 429, "reset_at": reset_at, "scope": scope,
                    "reason": "short usage limit"}
        return {"action": "long_limit", "status": 429, "reset_at": reset_at, "scope": scope,
                "inferred_reset": inferred, "reason": msg[:160] or "usage limit reached"}

    if "401" in code or "402" in code or ("403" in code and any(p in mlow for p in DEAD_PHRASES)) or (
            cls == "provider_error" and any(p in mlow for p in DEAD_PHRASES)):
        status = 401 if "401" in code else 402 if "402" in code else 403
        return {"action": "dead_account", "status": status, "reset_at": reset_at, "scope": "account",
                "reason": msg[:160] or "plan ended or account unavailable"}

    return {"action": "ignore", "status": 0, "reset_at": 0, "scope": scope, "reason": msg[:160]}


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


def pickup_text(item, from_label, to_label, reason, key):
    """Compact continuation prompt (bounded, zero raw context dump) for a fresh thread across any driver."""
    tid = item["thread_id"]
    wt = str(item.get("worktree") or "").strip()
    where = f" Checkout/worktree: {wt}." if wt else ""
    plan_note = " Keep in plan mode (do not edit files until approved)." if item.get("interaction_mode") == "plan" else ""
    short_reason = str(reason or "subscription limit")[:120]
    return (f"Pick up and continue thread {tid} (moved from {from_label} to {to_label}: {short_reason}).{where}{plan_note} "
            "Keep context lean: check `git status` and recent commits first to see what is already done on disk, "
            "then use `t3_thread_read` on that thread only for the open user requests and decisions—do not replay "
            "full tool logs or redo finished steps, and do not duplicate running delegates. Settle the old thread "
            f"once you have taken over. {marker_for(key)}")


def origin_thread_id(journal, thread_id):
    """Trace a thread back to the first thread in its pickup chain so the 24h cap bounds chains too."""
    cur = thread_id
    seen = {cur}
    by_new = {e.get("new_thread_id"): e for e in journal if e.get("new_thread_id")}
    while cur in by_new:
        prev = by_new[cur].get("origin_thread_id") or by_new[cur].get("thread_id") or ""
        if not prev or prev in seen:
            break
        seen.add(prev)
        cur = prev
    return cur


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


def _parent_thread_id(td):
    """Extract parentThreadId from T3 v2 thread payload (checks both lineage.parentThreadId and top-level)."""
    if not isinstance(td, dict):
        return ""
    lin = td.get("lineage")
    if isinstance(lin, dict) and lin.get("parentThreadId"):
        return str(lin["parentThreadId"])
    return str(td.get("parentThreadId") or "")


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
        # Filter settled & delegate-child threads in SQL so they cannot starve actionable failures.
        rows = con.execute("""
            SELECT t.thread_id, t.title, t.project_id, t.interaction_mode, t.runtime_mode,
                   t.archived_at, t.deleted_at, t.payload_json,
                   r.run_id, r.ordinal, r.status, COALESCE(r.completed_at, r.requested_at), r.provider_instance_id, r.payload_json
            FROM orchestration_v2_projection_threads t
            JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id
            WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
              AND json_extract(t.payload_json, '$.settledAt') IS NULL
              AND json_extract(t.payload_json, '$.parentThreadId') IS NULL
              AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
              AND r.ordinal = (SELECT MAX(ordinal) FROM orchestration_v2_projection_runs r2 WHERE r2.thread_id = t.thread_id)
              AND r.status = 'failed'
              AND COALESCE(r.completed_at, r.requested_at) > ?
            ORDER BY COALESCE(r.completed_at, r.requested_at) DESC
            LIMIT 250
        """, (cutoff,)).fetchall()
        items = []
        for row in rows:
            tid, title, pid, imode, rmode, _arch, _del, tjson, rid, ordinal, _st, comp_at, prov_id, rjson = row
            td = json.loads(tjson) if tjson else {}
            rd = json.loads(rjson) if rjson else {}
            if td.get("settledAt") or _parent_thread_id(td):
                continue  # skip settled threads and delegate children in v1
            err_row = con.execute(
                "SELECT payload_json FROM orchestration_v2_projection_turn_items "
                "WHERE thread_id = ? AND run_id = ? AND type = 'error' ORDER BY ordinal DESC LIMIT 1",
                (tid, rid),
            ).fetchone()
            err_doc = json.loads(err_row[0]) if err_row and err_row[0] else {}
            failure = err_doc.get("failure") if isinstance(err_doc, dict) else None
            prov_str = str(prov_id or rd.get("providerInstanceId") or "")
            cls = classify_failure(failure, now, driver=("antigravity" if "antigravity" in prov_str.lower() else ""),
                                   failed_at=_iso_ts(comp_at))
            if cls["action"] == "ignore":
                continue
            proot = ""
            if pid:
                try:
                    pr = con.execute("SELECT workspace_root FROM projection_projects WHERE project_id = ?", (pid,)).fetchone()
                    proot = str(pr[0] or "") if pr else ""
                except sqlite3.Error:
                    proot = ""
            items.append({
                "thread_id": tid, "title": str(title or "")[:120], "project_id": str(pid or ""),
                "project_root": proot,
                "worktree": str(td.get("worktreePath") or ""),
                "interaction_mode": str(imode or td.get("interactionMode") or "default"),
                "runtime_mode": str(rmode or td.get("runtimeMode") or "default"),
                "run_id": rid, "ordinal": int(ordinal or 0),
                "completed_at": _iso_ts(comp_at),
                "provider": prov_str,
                "model": str(((rd.get("modelSelection") or td.get("modelSelection") or {}).get("model")) or ""),
                "classification": cls,
            })
        return True, items, ""
    except sqlite3.Error as ex:
        return False, [], str(ex)
    finally:
        con.close()


def _has_active_limit_recovery(td, now):
    """True if T3 itself armed `limitRecovery` (autoResume) on this thread so spawning a second thread would clash."""
    if not isinstance(td, dict):
        return False
    lr = td.get("limitRecovery")
    if not isinstance(lr, dict):
        return False
    if lr.get("autoResume") is False:
        return False
    reset_at = _iso_ts(lr.get("resetAt"))
    return bool(lr.get("autoResume") or (reset_at and reset_at > now))


def thread_live_checks(home, thread_id, expected_run_id, worktree, project_id, marker="", now=None):
    """Re-inspect T3's DB directly before acting. Returns dict of safety flags."""
    now = now or time.time()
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
        limit_recovery_armed = _has_active_limit_recovery(td, now)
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
            # Failed children may resume hours later under a new task ID. Read
            # running work and armed retries in one snapshot across the reset.
            drows = con.execute(
                f"""
                WITH live AS (
                    SELECT DISTINCT thread_id FROM orchestration_v2_projection_runs
                    WHERE status IN ({statuses}) AND completed_at IS NULL
                )
                SELECT t.payload_json, t.project_id, live.thread_id
                FROM orchestration_v2_projection_threads t
                LEFT JOIN live ON live.thread_id = t.thread_id
                WHERE t.thread_id != ? AND (live.thread_id IS NOT NULL OR (
                    (t.project_id = ? OR ? = '') AND t.archived_at IS NULL AND t.deleted_at IS NULL
                    AND json_type(t.payload_json, '$.limitRecovery') = 'object'
                    AND json_extract(t.payload_json, '$.settledAt') IS NULL
                ))
                """, (thread_id, project_id, project_id),
            )
            for dp, project, live_id in drows:
                dd = json.loads(dp) if dp else {}
                if live_id is None and not _has_active_limit_recovery(dd, now):
                    continue
                if ((worktree and dd.get("worktreePath") == worktree)
                        or (not worktree and project == project_id and _parent_thread_id(dd) == thread_id)):
                    live_delegates += 1
        marker_found = False
        marker_thread_id = ""
        if marker:
            # Time-bounded lookup across T3 v2 messages & turn_items (avoids full-scanning multi-GB DBs).
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            since_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 2 * ACTIVE_WINDOW_S))
            if "orchestration_v2_projection_messages" in tables:
                mcols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_messages)").fetchall()}
                if "updated_at" in mcols:
                    mrow = con.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_messages "
                        "WHERE updated_at > ? AND instr(COALESCE(search_text, '') || ' ' || COALESCE(payload_json, ''), ?) > 0 LIMIT 1",
                        (since_iso, marker),
                    ).fetchone()
                else:
                    mrow = con.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_messages "
                        "WHERE instr(COALESCE(search_text, '') || ' ' || COALESCE(payload_json, ''), ?) > 0 LIMIT 1",
                        (marker,),
                    ).fetchone()
                if mrow and mrow[0]:
                    marker_found, marker_thread_id = True, str(mrow[0])
            if not marker_found and "orchestration_v2_projection_turn_items" in tables:
                tcols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_turn_items)").fetchall()}
                if "updated_at" in tcols:
                    mrow = con.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_turn_items "
                        "WHERE updated_at > ? AND type = 'user_message' AND instr(COALESCE(payload_json, ''), ?) > 0 LIMIT 1",
                        (since_iso, marker),
                    ).fetchone()
                else:
                    mrow = con.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_turn_items "
                        "WHERE type = 'user_message' AND instr(COALESCE(payload_json, ''), ?) > 0 LIMIT 1",
                        (marker,),
                    ).fetchone()
                if mrow and mrow[0]:
                    marker_found, marker_thread_id = True, str(mrow[0])
            if not marker_found and "projection_thread_messages" in tables:
                mrow = con.execute(
                    "SELECT thread_id FROM projection_thread_messages WHERE instr(text, ?) > 0 LIMIT 1",
                    (marker,),
                ).fetchone()
                if mrow and mrow[0]:
                    marker_found, marker_thread_id = True, str(mrow[0])
        return {
            "ok": True,
            "same_run": latest_run == expected_run_id,
            "latest_run": latest_run,
            "latest_status": latest_status,
            "pending_requests": int(pending_req or 0),
            "queued_or_active": int(queued_or_active or 0),
            "live_delegates": live_delegates,
            "limit_recovery_armed": limit_recovery_armed,
            "marker_found": marker_found,
            "marker_thread_id": marker_thread_id,
        }
    except sqlite3.Error as ex:
        return {"ok": False, "error": str(ex)}
    finally:
        con.close()


def lookup_thread(home, thread_id):
    """Read metadata for one thread from T3's read-only DB (for `box router continue THREAD`)."""
    path = db_path(home)
    if not os.path.exists(path):
        return None
    try:
        con = _open_ro(path)
    except sqlite3.Error:
        return None
    try:
        trow = con.execute(
            "SELECT title, project_id, interaction_mode, runtime_mode, payload_json "
            "FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if not trow:
            return None
        title, pid, imode, rmode, tjson = trow
        td = json.loads(tjson) if tjson else {}
        rrow = con.execute(
            "SELECT run_id, provider_instance_id, payload_json FROM orchestration_v2_projection_runs "
            "WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        rid = rrow[0] if rrow else ""
        prov = rrow[1] if rrow and rrow[1] else ""
        rd = json.loads(rrow[2]) if rrow and rrow[2] else {}
        model = str(((rd.get("modelSelection") or td.get("modelSelection") or {}).get("model")) or "")
        proot = ""
        if pid:
            try:
                pr = con.execute("SELECT workspace_root FROM projection_projects WHERE project_id = ?", (pid,)).fetchone()
                proot = str(pr[0] or "") if pr else ""
            except sqlite3.Error:
                proot = ""
        return {
            "thread_id": thread_id, "title": str(title or thread_id)[:120],
            "project_id": str(pid or ""), "project_root": proot,
            "worktree": str(td.get("worktreePath") or ""),
            "interaction_mode": str(imode or td.get("interactionMode") or "default"),
            "runtime_mode": str(rmode or td.get("runtimeMode") or "default"),
            "run_id": str(rid or ""), "provider": str(prov or rd.get("providerInstanceId") or ""),
            "model": model,
        }
    except sqlite3.Error:
        return None
    finally:
        con.close()


# ---------- target choice & move protocol ----------

def choose_target(item, router_state, now, table=None, tried=()):
    """Choose a replacement (provider_instance_id, model, label, why) for a failed thread.

    Prefers another sign-in of the same company/driver first, then a compatible model in the same tier.
    Never moves a plan-mode thread to a provider that doesn't support plan mode.
    Never selects a pay-per-token API-key or unverified-billing instance.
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
        pick = sbrouter.choose(same_driver, now, model=cur_model, starts_by_sub=starts,
                               allow_api_billing=False, allow_unverified_billing=False)
        if pick:
            target_model = cur_model or sbrouter.default_model_for_driver(cur_driver, table=table, plan_mode=plan_mode)
            if target_model:
                return pick["id"], target_model, pick["label"], pick["why"]

    # A model that ran on a plan that only resells it goes to its own company's sign-in, without the plan's effort suffix
    if cur_model and not sbrouter.serves(cur_driver, cur_model):
        home_driver = (sbrouter.model_info(cur_model, table) or {}).get("provider")
        pick = sbrouter.choose([s for sid, s in subs.items() if sid not in excluded and s.get("driver") == home_driver], now,
                               model=cur_model, starts_by_sub=starts, allow_api_billing=False, allow_unverified_billing=False)
        if pick:
            return pick["id"], re.sub(r"-(?:low|medium|high|xhigh)$", "", cur_model), pick["label"], pick["why"]

    # 2. Compatible same-tier model on another provider
    fams = sbrouter.compatible_models(cur_model, table, plan_mode=plan_mode)
    models_map = (table or {}).get("models") or {}
    if cur_model and not fams:
        # Unknown model slug: do not blindly send an incompatible model name to a different driver.
        return "", "", "", ""
    allowed_drivers = {models_map[f]["provider"] for f in fams if f in models_map}
    if plan_mode:
        plan_drivers = {v.get("provider") for v in models_map.values() if isinstance(v, dict) and v.get("plan_mode")}
        allowed_drivers = (allowed_drivers & plan_drivers) if allowed_drivers else plan_drivers
        if not allowed_drivers:
            return "", "", "", ""
    other = [s for sid, s in subs.items()
             if sid not in excluded and (not allowed_drivers or s.get("driver") in allowed_drivers)]
    if other:
        pick = sbrouter.choose(other, now, starts_by_sub=starts,
                               allow_api_billing=False, allow_unverified_billing=False)
        if pick:
            target_driver = (subs.get(pick["id"]) or {}).get("driver") or ""
            target_model = sbrouter.default_model_for_driver(
                target_driver, table=table, prefer_families=fams, plan_mode=plan_mode)
            if target_model:
                return pick["id"], target_model, pick["label"], pick["why"]
    return "", "", "", ""


def _t3_exec_env():
    env = dict(os.environ)
    try:
        import sbboxaccounts
        import sbboxcore
        env.update(sbboxcore.user_env())
        live = sbboxaccounts.t3_live_env(sbboxcore.HOME)
        if isinstance(live, dict):
            env.update(live)
    except Exception:
        pass
    return env


def _default_t3_exec(args, timeout=30):
    try:
        r = subprocess.run(["t3", *args, "--json"], env=_t3_exec_env(), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        data = {}
        for line in reversed((r.stdout or "").strip().splitlines()):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    data = parsed
                    break
            except ValueError:
                continue
        if not data and (r.stdout or "").strip():
            try:
                parsed = json.loads(r.stdout)
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                pass
        return r.returncode, data, (r.stderr or r.stdout or "").strip()[:240]
    except subprocess.TimeoutExpired:
        return -1, {"timeout": True}, "TimeoutExpired"
    except OSError as ex:
        return 1, {}, str(ex)


def move_thread(home, item, router_state, now, t3_exec=_default_t3_exec, check_fn=thread_live_checks,
                active=False, table=None, mode="pickup"):
    """Execute one step of the thread-successor protocol for `item`.

    When active=False (default), only records a plain-English report and never touches T3.
    When active=True:
      - mode='pickup' (default): starts a lean `/pickup` thread via `t3 thread start` (zero raw context dump);
      - mode='same_thread': switches provider in place via `t3 thread configure` and sends one guarded message.
    """
    tid, rid = item["thread_id"], item["run_id"]
    key = move_key(tid, rid)
    cls = item["classification"]
    if cls["action"] not in ("dead_account", "long_limit"):
        return {"action": cls["action"], "key": key}
    if cls["action"] == "long_limit" and cls["reset_at"] and cls["reset_at"] <= now:
        return {"action": "ignore", "key": key}
    journal = read_journal(home)
    for e in reversed(journal):
        if e.get("key") == key and e.get("state") in ("done", "dropped", "switched_only_held", "uncertain"):
            return {"action": "already_handled", "key": key, "state": e["state"]}

    # Wait for grace on long limits (dead accounts act immediately)
    if cls["action"] == "long_limit" and item["completed_at"] and now - item["completed_at"] < GRACE_S:
        return {"action": "grace_wait", "key": key}

    # Check if T3's retry is about to fire within 2 min
    if cls["reset_at"] and 0 < cls["reset_at"] - now < RETRY_GUARD_S:
        return {"action": "retry_imminent", "key": key}

    # Per-thread-chain 24 h cap and per-T3 1-min cap
    origin = origin_thread_id(journal, tid)
    recent_thread_moves = [e for e in journal
                           if (e.get("origin_thread_id") or e.get("thread_id")) == origin
                           and e.get("state") == "done"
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
        return {"action": "no_target", "key": key, "reason": "no healthy subscription available"}

    marker = marker_for(key)
    # Crash recovery: if a prior intent already sent our marker (same thread or pickup thread), finish as done!
    prior_intent = any(e.get("key") == key and e.get("state") == "intent" for e in journal)
    chk = check_fn(home, tid, rid, item["worktree"], item["project_id"], marker=marker)
    if not chk.get("ok"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "dropped", "reason": chk.get("error") or "check failed"})
        return {"action": "dropped", "key": key, "reason": chk.get("error")}
    if chk.get("marker_found"):
        rec_new = str(chk.get("marker_thread_id") or "")
        entry = {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                 "state": "done", "target_provider": target_prov, "reason": "marker already present"}
        if rec_new and rec_new != tid:
            entry["new_thread_id"] = rec_new
        append_journal(home, entry)
        return {"action": "done", "key": key, "new_thread_id": rec_new, "recovered": True}
    if prior_intent:
        # Prior attempt timed out and marker still cannot be confirmed: stop retrying automatically to prevent duplicates!
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "uncertain", "target_provider": target_prov,
                              "reason": "previous move timed out and could not be confirmed; manual check needed"})
        return {"action": "uncertain_manual", "key": key,
                "reason": "previous move timed out and could not be confirmed"}
    if not chk.get("same_run"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "dropped", "reason": "a newer run already started"})
        return {"action": "dropped", "key": key, "reason": "newer run already started"}
    if chk.get("limit_recovery_armed"):
        return {"action": "wait_t3_limit_recovery", "key": key,
                "reason": "T3 auto-resume is armed for this thread; skipping continuation to avoid duplicate agents"}
    if chk.get("live_delegates"):
        return {"action": "wait_delegates", "key": key, "reason": "delegates running or scheduled to resume in checkout"}
    if chk.get("pending_requests"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "dropped", "reason": "waiting for user answer"})
        return {"action": "dropped", "key": key, "reason": "waiting for user answer"}

    # Step 3: durable intent before mutating T3
    if not prior_intent:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "intent", "mode": mode, "from_provider": item["provider"],
                              "target_provider": target_prov, "target_model": target_model})

    from_label = ((router_state.get("subs") or {}).get(item["provider"]) or {}).get("label") or item["provider"]

    # Mode A (default): lean /pickup new thread (zero raw context dump, fresh prompt cache)
    if mode == "pickup":
        # `t3 thread start` cannot preserve plan mode or approval-required runtime mode: never silently downgrade them!
        if item.get("interaction_mode") == "plan" or item.get("runtime_mode") == "approval-required":
            append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin,
                                  "run_id": rid, "state": "dropped",
                                  "reason": "pickup skipped to preserve plan/approval mode (use same-thread switch)"})
            return {"action": "skipped_mode_guard", "key": key,
                    "reason": "pickup skipped to preserve plan/approval mode"}
        if chk.get("queued_or_active"):
            append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin,
                                  "run_id": rid, "state": "dropped", "reason": "thread has queued or active messages"})
            return {"action": "dropped", "key": key, "reason": "thread has queued or active messages"}
        project_ref = item.get("project_id") or item.get("project_root") or item.get("worktree") or ""
        if not project_ref:
            append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin,
                                  "run_id": rid, "state": "dropped", "reason": "thread has no project or worktree"})
            return {"action": "dropped", "key": key, "reason": "thread has no project or worktree"}
        if not target_model:
            return {"action": "no_target", "key": key, "reason": "no concrete target model available"}
        prompt = pickup_text(item, from_label, target_label, cls["reason"], key)
        title = str(item.get("title") or tid)[:80]
        args = ["thread", "start", "--provider", target_prov, "--model", target_model,
                "--title", f"Pickup: {title}", project_ref, prompt]
        rc, data, err = t3_exec(args, timeout=60)
        if rc == -1:
            return {"action": "uncertain_timeout", "key": key, "mode": "pickup", "target_provider": target_prov}
        if rc != 0:
            append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin,
                                  "run_id": rid, "state": "dropped", "reason": f"pickup start failed: {err}"})
            return {"action": "dropped", "key": key, "reason": err}
        new_tid = str((data or {}).get("threadId") or "")
        sbrouterusage.record_start_in_state(router_state, target_prov, now)
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin,
                              "new_thread_id": new_tid, "run_id": rid, "state": "done", "mode": "pickup",
                              "from_provider": item["provider"], "target_provider": target_prov,
                              "target_model": target_model, "why": why})
        sbrouterusage.append_decision(home, {"ts": int(now), "thread": new_tid or tid, "title": f"Pickup: {title}",
                                             "sub": target_prov, "label": target_label,
                                             "why": f"lean /pickup from {from_label}: {cls['reason']}"})
        return {"action": "done", "mode": "pickup", "key": key, "new_thread_id": new_tid,
                "target_provider": target_prov, "target_model": target_model, "sent": True}

    # Mode B (optional): same-thread switch (`t3 thread configure` + guarded `t3 thread send`)
    if not target_model:
        return {"action": "no_target", "key": key, "reason": "no concrete target model available"}
    cfg_args = ["thread", "configure", tid, "--provider", target_prov, "--model", target_model]
    rc, _data, err = t3_exec(cfg_args, timeout=30)
    if rc == -1:
        return {"action": "uncertain_timeout", "key": key, "mode": "same_thread", "target_provider": target_prov}
    if rc != 0:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "dropped", "reason": f"configure refused: {err}"})
        return {"action": "dropped", "key": key, "reason": err}

    # Re-check DB directly before sending!
    chk2 = check_fn(home, tid, rid, item["worktree"], item["project_id"], marker=marker)
    if not chk2.get("ok"):
        return {"action": "uncertain_check", "key": key, "target_provider": target_prov,
                "reason": chk2.get("error") or "db check failed"}
    if chk2.get("marker_found") or not chk2.get("same_run"):
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "done", "target_provider": target_prov,
                              "reason": "new run already started on target"})
        return {"action": "done", "key": key, "sent": False}
    if (chk2.get("queued_or_active") or chk2.get("pending_requests")
            or chk2.get("live_delegates") or chk2.get("limit_recovery_armed")):
        # T3 may have armed a retry or started a delegate during configure.
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "switched_only_held", "target_provider": target_prov,
                              "reason": "pending work or retry detected; switched provider only"})
        return {"action": "switched_only_held", "key": key, "target_provider": target_prov, "sent": False}

    # Send guarded continuation message
    msg = continuation_text(from_label, target_label, cls["reason"], key)
    rc2, _data2, err2 = t3_exec(["thread", "send", tid, msg], timeout=30)
    if rc2 == -1:
        # Timed out: DO NOT repeat blindly; next tick checks marker_found before acting.
        return {"action": "uncertain_timeout", "key": key, "target_provider": target_prov}
    if rc2 != 0:
        append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                              "state": "dropped", "reason": f"send failed: {err2}"})
        return {"action": "dropped", "key": key, "reason": err2}

    # Durable done
    sbrouterusage.record_start_in_state(router_state, target_prov, now)
    append_journal(home, {"ts": int(now), "key": key, "thread_id": tid, "origin_thread_id": origin, "run_id": rid,
                          "state": "done", "mode": "same_thread", "from_provider": item["provider"],
                          "target_provider": target_prov, "target_model": target_model, "why": why})
    sbrouterusage.append_decision(home, {"ts": int(now), "thread": tid, "title": item["title"],
                                         "sub": target_prov, "label": target_label,
                                         "why": f"continued from {from_label}: {cls['reason']}"})
    return {"action": "done", "mode": "same_thread", "key": key, "target_provider": target_prov,
            "target_model": target_model, "sent": True}


def _narrow_recorded_limit(sub, item, seen):
    """On upgrade, match an earlier account-wide 429 to this run without restarting its timer."""
    cls = item["classification"]
    if cls["status"] != 429:
        return False
    # Older releases used the first scan as the start of an inferred one-hour window.
    until = seen + NO_RESET_S if cls.get("inferred_reset") else cls["reset_at"]
    changed = False
    for row in (sub.get("refusal_state") or {}).get("out") or ():
        if isinstance(row, dict) and row.get("scope") == "account" and row.get("model") == item["model"] \
                and row.get("until") == until and row.get("reason") == cls["reason"]:
            row["scope"] = "model"
            changed = True
    return changed


def tick(home, cfg, now=None, t3_exec=_default_t3_exec):
    """Single-instance locked background pass: scan failed threads, update dead accounts, report or continue."""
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
        seen_ref = {k: v for k, v in (st.get("seen_refusals") or {}).items()
                    if isinstance(v, (int, float)) and now - float(v) < 2 * ACTIVE_WINDOW_S}
        changed_state = False
        for it in items:
            prov = it["provider"]
            cls = it["classification"]
            rkey = move_key(it["thread_id"], it["run_id"])
            sub = (st.get("subs") or {}).get(prov)
            if prov and isinstance(sub, dict):
                # As in sbpause, the model can select just one account behind a proxy.
                by_model = it["model"] and (sub.get("billing") == "proxy" or cls.get("scope") == "model")
                if rkey in seen_ref:
                    if by_model and _narrow_recorded_limit(sub, it, seen_ref[rkey]):
                        changed_state = True
                    continue
                # Do not re-poison a subscription that has already succeeded after this failure
                if float(sub.get("last_ok") or 0) >= float(it.get("completed_at") or 0) > 0:
                    seen_ref[rkey] = int(now)
                    changed_state = True
                    continue
                if cls["action"] == "dead_account":
                    st["subs"][prov] = sbrouter.record_refusal(
                        sub, cls["status"], now, scope="account", reason=cls["reason"])
                    seen_ref[rkey] = int(now)
                    changed_state = True
                elif cls["action"] == "long_limit":
                    st["subs"][prov] = sbrouter.record_refusal(
                        sub, 429, now, model=it["model"], reset_at=cls["reset_at"],
                        scope="model" if by_model else "account", reason=cls["reason"], weekly=True)
                    seen_ref[rkey] = int(now)
                    changed_state = True
        st["seen_refusals"] = seen_ref
        active = sbrouterusage.successor_enabled(cfg, home)
        mode = sbrouterusage.handoff_mode(cfg, home)
        results = []
        for it in items:
            res = move_thread(home, it, st, now, t3_exec=t3_exec, active=active, mode=mode)
            results.append(res)
            if res.get("action") == "done" and res.get("sent"):
                changed_state = True
        if changed_state:
            sbrouterusage.save_state(home, st)
        reports = [r for r in results if r.get("action") == "reported"]
        if reports:
            rep_path = os.path.join(home, REPORTS_REL)
            os.makedirs(os.path.dirname(rep_path), mode=0o700, exist_ok=True)
            sb.write_json(rep_path, {"ts": int(now), "reports": reports[-50:]}, mode=0o600)
        return {"ok": True, "active": active, "mode": mode, "found": len(items), "results": results}


def manual_continue(home, cfg, thread_id, same_thread=False, t3_exec=_default_t3_exec, now=None):
    """Explicit owner/user action (`box router continue THREAD [--same-thread]`).

    Defaults to a lean `/pickup` new thread so large prior contexts are not replayed across accounts.
    Locked and journaled under the thread's latest run key so `tick()` will not spawn a duplicate.
    """
    now = now or time.time()
    lock_path = journal_path(home) + ".lock"
    os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
    import sbcommon as sb
    with os.fdopen(sb.open_lock(lock_path), "r+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        st = sbrouterusage.read_state(home)
        found = lookup_thread(home, thread_id) or {}
        rid = found.get("run_id") or f"manual-{int(now)}"
        key = move_key(thread_id, rid)
        item = {
            "thread_id": thread_id, "title": found.get("title") or thread_id,
            "project_id": found.get("project_id") or "", "project_root": found.get("project_root") or "",
            "worktree": found.get("worktree") or "",
            "interaction_mode": found.get("interaction_mode") or "default",
            "runtime_mode": found.get("runtime_mode") or "default",
            "run_id": rid, "ordinal": 0, "completed_at": now,
            "provider": found.get("provider") or "", "model": found.get("model") or "",
            "classification": {"action": "dead_account", "status": 0, "reset_at": 0, "reason": "manual continue"},
        }
        target_prov, target_model, target_label, why = choose_target(item, st, now)
        if not target_prov or not target_model:
            return {"ok": False, "error": "No healthy flat-rate subscription is available to continue this thread."}
        journal = read_journal(home)
        origin = origin_thread_id(journal, thread_id)
        if not same_thread:
            from_label = ((st.get("subs") or {}).get(item["provider"]) or {}).get("label") or item["provider"] or "previous subscription"
            prompt = pickup_text(item, from_label, target_label, "manual continue", key)
            project_ref = item["project_id"] or item["project_root"] or item["worktree"] or "."
            args = ["thread", "start", "--provider", target_prov, "--model", target_model,
                    "--title", f"Pickup: {item['title'][:80]}", project_ref, prompt]
            rc, data, err = t3_exec(args, timeout=60)
            if rc != 0:
                return {"ok": False, "error": f"Could not start a pickup thread: {err}"}
            new_tid = str((data or {}).get("threadId") or "")
            sbrouterusage.record_start_in_state(st, target_prov, now)
            sbrouterusage.save_state(home, st)
            append_journal(home, {"ts": int(now), "key": key, "thread_id": thread_id, "origin_thread_id": origin,
                                  "new_thread_id": new_tid, "run_id": rid, "state": "done", "mode": "pickup",
                                  "from_provider": item["provider"], "target_provider": target_prov,
                                  "target_model": target_model, "why": "manual continue"})
            return {"ok": True, "mode": "pickup", "thread_id": new_tid,
                    "provider": target_prov, "label": target_label, "why": why,
                    "message": f"Started a lean /pickup thread on {target_label} to continue {thread_id}."}
        cfg_args = ["thread", "configure", thread_id, "--provider", target_prov, "--model", target_model]
        rc, _, err = t3_exec(cfg_args, timeout=30)
        if rc != 0:
            return {"ok": False, "error": f"Could not switch {thread_id}: {err}"}
        sbrouterusage.record_start_in_state(st, target_prov, now)
        sbrouterusage.save_state(home, st)
        append_journal(home, {"ts": int(now), "key": key, "thread_id": thread_id, "origin_thread_id": origin,
                              "run_id": rid, "state": "done", "mode": "same_thread",
                              "from_provider": item["provider"], "target_provider": target_prov,
                              "target_model": target_model, "why": "manual continue"})
        return {"ok": True, "mode": "same_thread", "thread_id": thread_id, "provider": target_prov,
                "label": target_label, "why": why,
                "message": f"Switched {thread_id} to {target_label}. Send a message there to continue."}
