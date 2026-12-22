"""Background usage readings from official tools and T3's read-only database (lib/sbrouter.py).

Runs on a background tick, never inside the placement hook. Reads only official interfaces (for Codex:
`codex app-server` `account/rateLimits/read`, per CODEX_HOME profile; for live agent counts: T3's read-only
statev2.sqlite). Never stores tokens, keys, or email addresses in router.json (mode 0600).

Stdlib only.
"""

import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.parse

import sbcommon as sb
import sbrouter

ROUTER_REL = os.path.join(".sharedbox", "router.json")
ROUTER_ON_REL = os.path.join(".sharedbox", "router-on")
ROUTER_SUCCESSOR_ON_REL = os.path.join(".sharedbox", "router-successor-on")
ROUTER_LOG_REL = os.path.join(".sharedbox", "router-decisions.jsonl")
ASK_TIMEOUT = 15
ACTIVE_STATUSES = ("running", "starting", "queued", "pending", "waiting")
LOG_KEEP = 200


def state_path(home):
    return os.path.join(home, ROUTER_REL)


def router_enabled(cfg, home):
    """Per-account opt-in (or machine-wide ROUTER=1). Off by default."""
    if str(cfg.get("ROUTER") or "0").strip().lower() in ("1", "on", "true", "yes"):
        return True
    return os.path.exists(os.path.join(home, ROUTER_ON_REL))


def successor_enabled(cfg, home):
    """Automatic same-thread switch on limit/dead account. Off by default."""
    if str(cfg.get("ROUTER_SUCCESSOR") or "off").strip().lower() in ("1", "on", "true", "yes", "active"):
        return True
    return os.path.exists(os.path.join(home, ROUTER_SUCCESSOR_ON_REL))


def set_flag(home, rel, on):
    path = os.path.join(home, rel)
    if on:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        open(path, "a").close()
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def read_state(home):
    d = sb.read_json(state_path(home), {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("v", 1)
    d.setdefault("subs", {})
    d.setdefault("prefs", {})
    d.setdefault("starts", {})
    return d


def save_state(home, data):
    path = state_path(home)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    sb.write_json_durable(path, data, mode=0o600)


def append_decision(home, entry):
    path = os.path.join(home, ROUTER_LOG_REL)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    try:
        if os.path.getsize(path) > 400 * LOG_KEEP * 2:
            lines = read_decisions(home, LOG_KEEP)
            tmp = f"{path}.tmp-{os.getpid()}"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write("".join(json.dumps(e, sort_keys=True) + "\n" for e in lines))
            os.replace(tmp, path)
    except OSError:
        pass


def read_decisions(home, n=30):
    path = os.path.join(home, ROUTER_LOG_REL)
    try:
        with open(path) as f:
            lines = f.read().splitlines()[-n:]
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


# ---------- T3 provider instances and live active agent counts ----------

def t3_base(home):
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(home, ".t3"), "userdata")


def provider_instances(home):
    """Enabled T3 provider instances from settings.json: {id: {driver, label, home_path, env}}."""
    try:
        with open(os.path.join(t3_base(home), "settings.json")) as f:
            inst = json.load(f).get("providerInstances") or {}
    except (OSError, ValueError):
        inst = {}
    merged = {"claudeAgent": {"driver": "claudeAgent", "displayName": "Claude"},
              "codex": {"driver": "codex", "displayName": "ChatGPT"}, **inst}
    out = {}
    for sid, v in merged.items():
        if not isinstance(v, dict) or v.get("enabled") is False:
            continue
        driver = str(v.get("driver") or "")
        if driver not in ("claudeAgent", "codex", "antigravity"):
            continue
        hp = str(v.get("homePath") or "").strip()
        env_map = {}
        for e in v.get("environment") or []:
            if isinstance(e, dict) and e.get("name"):
                env_map[str(e["name"])] = str(e.get("value") or "")
        out[sid] = {"id": sid, "driver": driver, "label": str(v.get("displayName") or sid),
                    "home_path": os.path.expanduser(hp) if hp else "", "env_names": sorted(env_map)}
    return out


def active_agents_by_instance(home, now=None):
    """{provider_instance_id: count} of currently running/active turns from T3's read-only DB."""
    now = now or time.time()
    db = os.path.join(t3_base(home), "statev2.sqlite")
    if not os.path.exists(db):
        return {}
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 86400))
    statuses = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return {}
    try:
        rows = con.execute(
            f"SELECT COALESCE(provider_instance_id, provider), COUNT(*) FROM orchestration_v2_projection_runs "
            f"WHERE status IN ({statuses}) AND completed_at IS NULL AND requested_at > ? "
            f"GROUP BY COALESCE(provider_instance_id, provider)",
            (cutoff,),
        ).fetchall()
        return {str(k): int(v) for k, v in rows if k}
    except sqlite3.Error:
        return {}
    finally:
        con.close()


# ---------- official tool readers ----------

def parse_codex_rate_limits(result, now):
    """Parse the JSON-RPC result of `account/rateLimits/read` into router window records."""
    if not isinstance(result, dict):
        return []
    rl = result.get("rateLimits") if isinstance(result.get("rateLimits"), dict) else result
    windows = []
    for key, kind in (("primary", "5h"), ("secondary", "week"), ("fiveHour", "5h"), ("weekly", "week")):
        w = rl.get(key)
        if not isinstance(w, dict):
            continue
        used = w.get("usedPercent")
        if used is None:
            used = w.get("used_percent")
        if used is None:
            continue
        try:
            left = max(0.0, min(1.0, 1.0 - float(used) / 100.0))
        except (TypeError, ValueError):
            continue
        resets_at = 0
        raw_reset = w.get("resetsAt") or w.get("resets_at") or w.get("resetAt")
        if isinstance(raw_reset, (int, float)) and raw_reset > 0:
            resets_at = int(raw_reset / 1000) if raw_reset > 1e12 else int(raw_reset)
        elif isinstance(raw_reset, str) and raw_reset:
            import calendar
            try:
                resets_at = calendar.timegm(time.strptime(raw_reset[:19], "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                resets_at = 0
        windows.append({"kind": kind, "left": round(left, 4), "resets_at": resets_at,
                        "read_at": int(now), "source": "codex-app-server"})
    return windows


def read_codex_usage(codex_home="", base_env=None, now=None):
    """Query `codex app-server` `account/rateLimits/read` (official Codex protocol, uses no quota).
    Returns (windows, error_code): error_code is 401 when unauthorized, 0 otherwise."""
    now = now or time.time()
    env = {k: v for k, v in (base_env if base_env is not None else os.environ).items() if k != "OPENAI_API_KEY"}
    if codex_home:
        env["CODEX_HOME"] = codex_home
    try:
        p = subprocess.Popen(["codex", "app-server"], env=env, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    except OSError:
        return [], 0

    def stop():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    timer = threading.Timer(ASK_TIMEOUT, stop)
    timer.start()
    try:
        for m in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "treehouse", "version": "1"}}},
                  {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}):
            p.stdin.write(json.dumps(m) + "\n")
        p.stdin.flush()
        for line in p.stdout:
            try:
                d = json.loads(line[line.index("{"):line.rindex("}") + 1])
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("id") != 2:
                continue
            err = d.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
                if "401" in msg or "sign in again" in msg.lower():
                    return [], 401
                return [], 0
            return parse_codex_rate_limits(d.get("result"), now), 0
    except OSError:
        pass
    finally:
        timer.cancel()
        stop()
        try:
            p.communicate(timeout=2)
        except Exception:
            pass
    return [], 0


def update_burn(prev_windows, new_windows, plan_units, prev_burn):
    """Estimate measured burn (units/hour) from the drop in remaining fraction between readings.
    If remaining rose without a reset, drops burn history (returns 0.0)."""
    prev_by_kind = {w.get("kind"): w for w in prev_windows or () if isinstance(w, dict)}
    burns = []
    for w in new_windows or ():
        kind = w.get("kind")
        old = prev_by_kind.get(kind)
        if not old:
            continue
        dt_h = (float(w.get("read_at") or 0) - float(old.get("read_at") or 0)) / 3600.0
        if dt_h <= 0.01 or dt_h > 2.0:
            continue
        old_left, new_left = float(old.get("left") or 0), float(w.get("left") or 0)
        if new_left > old_left + 0.02:
            # window reset or quota increased: reset burn history
            return 0.0
        delta = max(0.0, old_left - new_left)
        if delta > 0:
            sz = sbrouter.window_size(w, plan_units)
            burns.append((delta * sz) / dt_h)
    if burns:
        return round(max(burns), 5)
    return float(prev_burn or 0.0)


def refresh_usage(home, now=None, codex_reader=read_codex_usage):
    """Background pass: update subscription list, live agent counts, and official-tool usage in router.json."""
    now = now or time.time()
    st = read_state(home)
    insts = provider_instances(home)
    agents = active_agents_by_instance(home, now)
    subs = st.get("subs") or {}
    prefs = st.get("prefs") or {}

    for sid, info in insts.items():
        cur = dict(subs.get(sid) or {})
        cur.update(id=sid, driver=info["driver"], label=cur.get("label") or info["label"],
                   agents=agents.get(sid, 0), agents_at=int(now),
                   preference=prefs.get(sid, cur.get("preference") or "normal"),
                   plan_units=float(cur.get("plan_units") or 1.0))
        if info["driver"] == "codex":
            wins, err = codex_reader(info["home_path"], now=now)
            if err == 401:
                cur = sbrouter.record_refusal(cur, 401, now, scope="account", reason="sign-in expired")
            elif wins:
                cur["burn"] = update_burn(cur.get("windows"), wins, cur["plan_units"], cur.get("burn"))
                cur["windows"] = wins
                cur = sbrouter.record_success(cur, now, good_usage=True)
        subs[sid] = cur

    # Drop stale starts older than START_GONE_S
    starts = st.get("starts") or {}
    for sid in list(starts):
        kept = [e for e in starts[sid] if isinstance(e, dict) and -60 < now - float(e.get("ts") or 0) < sbrouter.START_GONE_S]
        if kept:
            starts[sid] = kept
        else:
            starts.pop(sid, None)

    st["subs"] = subs
    st["starts"] = starts
    st["updated_at"] = int(now)
    save_state(home, st)
    return st


def summary_for_peer(home, now=None):
    """Safe, token-free summary carried in `_route-info` so other machines see recent readings and starts."""
    now = now or time.time()
    st = read_state(home)
    out = {}
    for sid, s in (st.get("subs") or {}).items():
        if not isinstance(s, dict):
            continue
        out[sid] = {
            "id": sid, "driver": s.get("driver") or "", "label": s.get("label") or sid,
            "agents": int(s.get("agents") or 0), "burn": float(s.get("burn") or 0.0),
            "plan_units": float(s.get("plan_units") or 1.0),
            "windows": list(s.get("windows") or ()),
            "refusal_state": s.get("refusal_state") or {},
            "recent_starts": round(sbrouter.recent_starts_weight((st.get("starts") or {}).get(sid), now), 2),
        }
    return out
