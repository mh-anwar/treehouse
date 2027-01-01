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
ROUTER_HANDOFF_MODE_REL = os.path.join(".sharedbox", "router-handoff-mode")
ROUTER_LOG_REL = os.path.join(".sharedbox", "router-decisions.jsonl")
ASK_TIMEOUT = 15
ACTIVE_STATUSES = ("preparing", "running", "starting", "queued", "pending", "waiting")
LOG_KEEP = 200
API_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY")
CLOUD_BILLING_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
PROXY_URL_VARS = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL")
HANDOFF_MODES = ("pickup", "same_thread")


def _is_own_url(url):
    """On this machine or one of the linked ones (BOXES, by address or Tailscale name): the person's own proxy, which one
    machine can run for all of them. No vendor or gateway has such an address."""
    try:
        host = (urllib.parse.urlparse(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    boxes = sb.boxes(sb.load_config())
    return bool(host) and (host in boxes.values() or host in boxes or host.endswith(".ts.net") and host.split(".")[0] in boxes)


def state_path(home):
    return os.path.join(home, ROUTER_REL)


def router_enabled(cfg, home):
    """Per-account opt-in (or machine-wide ROUTER=1). Off by default."""
    if str(cfg.get("ROUTER") or "0").strip().lower() in ("1", "on", "true", "yes"):
        return True
    return os.path.exists(os.path.join(home, ROUTER_ON_REL))


def successor_enabled(cfg, home):
    """Automatic thread continuation on limit/dead account. Off by default."""
    if str(cfg.get("ROUTER_SUCCESSOR") or "off").strip().lower() in ("1", "on", "true", "yes", "active"):
        return True
    return os.path.exists(os.path.join(home, ROUTER_SUCCESSOR_ON_REL))


def handoff_mode(cfg, home):
    """How automatic thread continuation hands off work: 'pickup' (default, lean new thread) or 'same_thread'."""
    p = os.path.join(home, ROUTER_HANDOFF_MODE_REL)
    try:
        with open(p) as f:
            v = f.read().strip().lower().replace("-", "_")
        if v in HANDOFF_MODES:
            return v
    except OSError:
        pass
    v = str(cfg.get("ROUTER_HANDOFF") or "pickup").strip().lower().replace("-", "_")
    return v if v in HANDOFF_MODES else "pickup"


def set_handoff_mode(home, mode):
    m = str(mode or "pickup").strip().lower().replace("-", "_")
    if m not in HANDOFF_MODES:
        raise ValueError(f"unknown handoff mode: {mode}")
    p = os.path.join(home, ROUTER_HANDOFF_MODE_REL)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(m + "\n")
    return m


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


def _nonempty(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _claude_has_api_key_helper(config_dir):
    """True if Claude's settings.json defines `apiKeyHelper` (supplies a pay-per-token API key dynamically)."""
    p = os.path.join(config_dir, "settings.json")
    try:
        with open(p) as f:
            doc = json.load(f)
        return isinstance(doc, dict) and bool(str(doc.get("apiKeyHelper") or "").strip())
    except (OSError, ValueError):
        return False


def _claude_oauth_subscription(cred_path):
    """True iff Claude `.credentials.json` holds a flat-rate OAuth login (not signed-out/mcp-only or Console API)."""
    if not _nonempty(cred_path):
        return False
    try:
        with open(cred_path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    oauth = doc.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return False
    if not (oauth.get("accessToken") or oauth.get("refreshToken")):
        return False
    sub_type = str(oauth.get("subscriptionType") or "").strip().lower()
    if sub_type in ("api", "console", "api_key", "payg"):
        return False
    return True


def detect_billing(driver, home, home_path="", env_map=None, proc_env=None):
    """Classify how a T3 provider instance bills usage without ever storing or printing secrets.

    Respects real CLI auth precedence: environment API keys and cloud-billing flags (Bedrock/Vertex/Foundry)
    override OAuth credential files, and external base URLs or direct API keys are never mistaken for local proxies.
    Returns:
      - 'api_key': pay-per-token API key or cloud billing (excluded from automatic routing and failover by default)
      - 'proxy': custom *_BASE_URL endpoint on this or a linked machine, without a direct vendor API key
      - 'subscription': confirmed OAuth subscription login
      - 'unknown': no confirmed credentials found
    """
    raw_env = {str(k): str(v or "") for k, v in (env_map or {}).items()}
    proc_env = proc_env if proc_env is not None else os.environ

    def eff_env(k):
        if k in raw_env:
            return raw_env[k].strip()
        return str(proc_env.get(k) or "").strip()

    # 1. Explicit cloud pay-per-token billing flags always win
    if any(eff_env(k).lower() in ("1", "true", "yes", "on") for k in CLOUD_BILLING_VARS):
        return "api_key"
    # 2. Direct API keys configured on the instance itself (even alongside a custom base URL -> paid gateway/API!)
    if any(raw_env.get(k, "").strip() for k in API_KEY_VARS):
        return "api_key"
    # 3. Custom base URL: only one on the person's own machines without a direct vendor API key counts as a subscription proxy
    base_url = next((raw_env.get(k, "").strip() for k in PROXY_URL_VARS if raw_env.get(k, "").strip()), "")
    if base_url:
        return "proxy" if _is_own_url(base_url) else "api_key"
    if raw_env.get("ANTHROPIC_AUTH_TOKEN", "").strip():
        return "api_key"

    if driver == "codex":
        # Codex CLI prefers OPENAI_API_KEY / CODEX_API_KEY env over auth.json
        if eff_env("OPENAI_API_KEY") or eff_env("CODEX_API_KEY"):
            return "api_key"
        cdir = home_path or os.path.expanduser(eff_env("CODEX_HOME")) or os.path.join(home, ".codex")
        auth_path = os.path.join(cdir, "auth.json")
        if _nonempty(auth_path):
            try:
                with open(auth_path) as f:
                    doc = json.load(f)
            except (OSError, ValueError):
                doc = {}
            if isinstance(doc, dict):
                tokens = doc.get("tokens") if isinstance(doc.get("tokens"), dict) else {}
                auth_mode = str(doc.get("auth_mode") or "").strip().lower()
                if auth_mode in ("api_key", "apikey") or (doc.get("OPENAI_API_KEY") and not (tokens.get("id_token") or tokens.get("access_token"))):
                    return "api_key"
                if tokens.get("id_token") or tokens.get("access_token"):
                    return "subscription"
        return "unknown"

    if driver == "claudeAgent":
        # Claude Code prefers ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / apiKeyHelper over OAuth files
        if eff_env("ANTHROPIC_API_KEY") or eff_env("ANTHROPIC_AUTH_TOKEN"):
            return "api_key"
        cdir = home_path or os.path.expanduser(raw_env.get("CLAUDE_CONFIG_DIR", "").strip())
        if _claude_has_api_key_helper(cdir or os.path.join(home, ".claude")):
            return "api_key"
        if eff_env("CLAUDE_CODE_OAUTH_TOKEN"):
            return "subscription"
        if cdir:
            return "subscription" if _claude_oauth_subscription(os.path.join(cdir, ".credentials.json")) else "unknown"
        if _claude_oauth_subscription(os.path.join(home, ".claude", ".credentials.json")) or _nonempty(
                os.path.join(home, ".config", "treehouse", "claude-token")):
            return "subscription"
        return "unknown"

    if driver == "antigravity":
        if eff_env("GEMINI_API_KEY") or eff_env("GOOGLE_API_KEY"):
            return "api_key"
        adir = home_path or os.path.expanduser(raw_env.get("ANTIGRAVITY_HOME", "").strip())
        if adir:
            if _nonempty(os.path.join(adir, "antigravity-oauth-token")) or _nonempty(
                    os.path.join(adir, "antigravity-cli", "antigravity-oauth-token")):
                return "subscription"
            return "unknown"
        if _nonempty(os.path.join(home, ".gemini", "antigravity-cli", "antigravity-oauth-token")):
            return "subscription"
        return "unknown"

    return "unknown"


def provider_instances(home, proc_env=None):
    """Enabled T3 provider instances from settings.json: {id: {driver, label, home_path, env_names, billing}}."""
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
        env_map = {}
        for e in v.get("environment") or []:
            if isinstance(e, dict) and e.get("name"):
                env_map[str(e["name"])] = str(e.get("value") or "")
        # Usage and account fingerprints must read the same profile as the provider and the billing check.
        env_key = {"codex": "CODEX_HOME", "claudeAgent": "CLAUDE_CONFIG_DIR", "antigravity": "ANTIGRAVITY_HOME"}[driver]
        inherited = proc_env if proc_env is not None else os.environ
        hp = str(v.get("homePath") or "").strip() or str(env_map.get(env_key, inherited.get(env_key)) or "").strip()
        exp_hp = os.path.expanduser(hp) if hp else ""
        billing = detect_billing(driver, home, home_path=exp_hp, env_map=env_map, proc_env=proc_env)
        out[sid] = {"id": sid, "driver": driver, "label": str(v.get("displayName") or sid),
                    "home_path": exp_hp, "env_names": sorted(env_map), "billing": billing}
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
        cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_runs)").fetchall()}
        prov_expr = ("COALESCE(provider_instance_id, provider, json_extract(payload_json, '$.providerInstanceId'))"
                     if "provider" in cols else
                     "COALESCE(provider_instance_id, json_extract(payload_json, '$.providerInstanceId'))")
        rows = con.execute(
            f"SELECT {prov_expr}, COUNT(*) FROM orchestration_v2_projection_runs "
            f"WHERE status IN ({statuses}) AND completed_at IS NULL AND requested_at > ? "
            f"GROUP BY {prov_expr}",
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
    env = {k: v for k, v in (base_env if base_env is not None else os.environ).items()
           if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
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
            # this window reset or quota increased: skip only this window, keep other windows' burn
            continue
        delta = max(0.0, old_left - new_left)
        if delta > 0:
            sz = sbrouter.window_size(w, plan_units)
            burns.append((delta * sz) / dt_h)
    if burns:
        return round(max(burns), 5)
    return float(prev_burn or 0.0)


def record_start_in_state(st, sub_id, now, n=1):
    """Record a start (and `last_unknown_start` if the sub has no fresh window) inside `st` in-memory."""
    starts = st.setdefault("starts", {})
    kept = [e for e in (starts.get(sub_id) or ()) if isinstance(e, dict) and -60 < now - float(e.get("ts") or 0) < sbrouter.START_GONE_S]
    kept.append({"ts": int(now), "n": n})
    starts[sub_id] = kept[-50:]
    sub = (st.get("subs") or {}).get(sub_id)
    if isinstance(sub, dict) and not sub.get("windows"):
        sub["last_unknown_start"] = int(now)


def record_start(home, sub_id, now=None, n=1):
    """Persist a start into router.json so peer `_route-info`, `tick`, and `UNKNOWN_COOLDOWN_S` see it."""
    now = now or time.time()
    st = read_state(home)
    record_start_in_state(st, sub_id, now, n=n)
    save_state(home, st)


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
                   billing=info.get("billing") or "unknown",
                   agents=agents.get(sid, 0), agents_at=int(now),
                   preference=prefs.get(sid, cur.get("preference") or "normal"),
                   plan_units=float(cur.get("plan_units") or 1.0))
        if info["driver"] == "codex" and info.get("billing") == "subscription":
            wins, err = codex_reader(info["home_path"], now=now)
            if err == 401:
                cur = sbrouter.record_refusal(cur, 401, now, scope="account", reason="sign-in expired")
            elif wins:
                cur["burn"] = update_burn(cur.get("windows"), wins, cur["plan_units"], cur.get("burn"))
                cur["windows"] = wins
                cur = sbrouter.record_success(cur, now, good_usage=True)
        subs[sid] = cur

    # Prune instances removed or disabled in T3 settings.json (prefs kept separately)
    subs = {sid: cur for sid, cur in subs.items() if sid in insts}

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


def _strip_refusal_reasons(refs):
    """Sanitize refusal_state for peer export: structured status/scope/until/model only, never raw provider error text."""
    if not isinstance(refs, dict):
        return {}
    out = {}
    for k in ("dead", "out", "short"):
        if isinstance(refs.get(k), list):
            out[k] = [{f: e[f] for f in ("scope", "model", "until", "at") if f in e}
                      for e in refs[k] if isinstance(e, dict)]
    if isinstance(refs.get("disabled_models"), list):
        out["disabled_models"] = list(refs["disabled_models"])
    if isinstance(refs.get("transient"), dict):
        tr = refs["transient"]
        out["transient"] = {f: tr[f] for f in ("since", "last", "until") if f in tr}
    return out


def billing_for_peer(home):
    """Minimal {instance_id: billing} map exported even when ROUTER=0 so remote placement never hits an API key."""
    return {sid: info.get("billing") or "unknown" for sid, info in provider_instances(home).items()}


def summary_for_peer(home, cfg=None, now=None):
    """Safe, token-free summary carried in `_route-info` when ROUTER is enabled (empty dict when ROUTER is off)."""
    if cfg is not None and not router_enabled(cfg, home):
        return {}
    now = now or time.time()
    st = read_state(home)
    out = {}
    for sid, s in (st.get("subs") or {}).items():
        if not isinstance(s, dict):
            continue
        out[sid] = {
            "id": sid, "driver": s.get("driver") or "", "label": s.get("label") or sid,
            "billing": s.get("billing") or "unknown",
            "agents": int(s.get("agents") or 0), "burn": float(s.get("burn") or 0.0),
            "plan_units": float(s.get("plan_units") or 1.0),
            "windows": list(s.get("windows") or ()),
            "refusal_state": _strip_refusal_reasons(s.get("refusal_state")),
            "recent_starts": round(sbrouter.recent_starts_weight((st.get("starts") or {}).get(sid), now), 2),
        }
    return out
