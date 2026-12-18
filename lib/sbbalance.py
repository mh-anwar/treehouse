"""Agent balancing: new T3 threads and delegates start on a machine with room when this one is struggling.

  box pick [--json]       is this machine struggling, and where new agent threads should start (with the T3
                          environmentId of that machine, for T3's orchestration tools)
  box _balance-hook       Claude Code PreToolUse hook on T3's thread-starting tools (delegate_task,
                          t3_thread_launch, create_threads); see hook_decide()

Why a hook and not a T3 setting (docs/multibox.md, "Agent balancing"): T3 has no server-side setting for the machine
new threads start on. Its own load balancing (Settings > Environments > Load balancing) is a client setting kept in
the browser or desktop app, off by default, and only applies to threads a person starts in a project that exists on
several machines. What treehouse can own is the agents: every thread or delegate an agent starts goes through one of
three T3 tools, and Claude Code lets a hook see (and refuse) each call before it runs.

"Struggling" (struggle_reasons) is any of, with thresholds from sharedbox.conf:
  memory pressure   /proc/pressure/memory some avg60 >= BALANCE_MEM_PSI (%): tasks stall waiting for memory
  load per core     load1 / cores >= BALANCE_LOAD_PER_CORE: more runnable work than cores
  free memory       MemAvailable < BALANCE_MIN_FREE_GB (auto: 10% of RAM, at least 2 GB): a new agent's tests and
                    builds would push someone into reclaim
  agents            agent processes (claude/codex/opencode, every account) >= BALANCE_MAX_AGENTS (auto: 3 per core)
Hysteresis (update_state): a machine starts struggling on the first sample over any threshold, and only stops after
every signal has stayed under BALANCE_CALM (a fraction of its threshold) for BALANCE_CALM_MIN minutes, so the answer
doesn't flap while load hovers at a threshold. The state is per account (~/.sharedbox/balance.json): each account
samples when its agents ask.

Stdlib only. Pure functions (signals in, decisions out) so the thresholds, hysteresis, pick and hook are unit-tested
without /proc, the network or T3.
"""

import hashlib
import json
import os
import re
import subprocess
import time

STATE_REL = os.path.join(".sharedbox", "balance.json")
ENVS_REL = os.path.join(".sharedbox", "t3-envs.json")
HOOK_REL = os.path.join(".sharedbox", "balance-hook.json")
ENVS_TTL = 6 * 3600       # T3 environment ids barely change (a re-link keeps the id): refresh a few times a day
RETRY_WINDOW = 1800       # an unchanged call repeated within this many seconds after a refusal runs here
HOOK_TOOLS = ("delegate_task", "t3_thread_launch", "create_threads")
HOOK_MATCHER = r"mcp__.*__(delegate_task|t3_thread_launch|create_threads)"


# ---------- thresholds ----------

def _num(cfg, key, default):
    try:
        return float(str(cfg.get(key) or "").strip())
    except ValueError:
        return default


def enabled(cfg):
    return str(cfg.get("BALANCE", "1")).strip().lower() not in ("0", "", "off", "no", "false")


def thresholds(cfg, ncpu, mem_total):
    """{signal: threshold} for this machine. `auto` values depend on its size; a bad value falls back to the
    default. A threshold of 0 turns that signal off."""
    ncpu = max(1, int(ncpu or 1))
    gb = (mem_total or 0) / (1 << 30)
    free = str(cfg.get("BALANCE_MIN_FREE_GB") or "auto").strip().lower()
    agents = str(cfg.get("BALANCE_MAX_AGENTS") or "auto").strip().lower()
    return {
        "mem_psi": max(0.0, _num(cfg, "BALANCE_MEM_PSI", 10.0)),
        "load_per_core": max(0.0, _num(cfg, "BALANCE_LOAD_PER_CORE", 1.5)),
        "min_free_gb": round(max(2.0, gb * 0.1), 1) if free == "auto" else max(0.0, _num(cfg, "BALANCE_MIN_FREE_GB", 2.0)),
        "max_agents": 3 * ncpu if agents == "auto" else max(0, int(_num(cfg, "BALANCE_MAX_AGENTS", 3 * ncpu))),
    }


def calm_fraction(cfg):
    f = _num(cfg, "BALANCE_CALM", 0.7)
    return f if 0.1 <= f <= 1 else 0.7


def calm_minutes(cfg):
    return max(0.0, _num(cfg, "BALANCE_CALM_MIN", 10.0))


# ---------- signals ----------

def local_signals(sb):
    """This machine's numbers: {mem_psi, load_per_core, free_gb, agents, ncpu, mem_total}. Reads /proc only."""
    b = sb.box_load()
    ncpu = b["ncpu"] or 1
    return {"mem_psi": round(b["psi_mem"], 1), "load_per_core": round(b["loadavg"][0] / ncpu, 2),
            "free_gb": round(b["mem_avail"] / (1 << 30), 1), "agents": len(sb.agent_processes()),
            "ncpu": ncpu, "mem_total": b["mem_total"]}


def peer_signals(d):
    """The same numbers from a peer's /api/box answer (any field may be missing or odd: machines on an older treehouse
    leave out memory pressure and agents, which are then not judged; free memory then comes from the used
    percentage). None when it isn't an answer at all."""
    def num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
    if not isinstance(d, dict) or not num(d.get("ncpu")):
        return None
    ncpu = num(d["ncpu"])
    total, free, mem = num(d.get("mem_total_b")), num(d.get("mem_avail_b")), num(d.get("mem"))
    if free is None and total and mem is not None:
        free = total * (1 - mem / 100)
    agents = d.get("agents")
    return {"mem_psi": num(d.get("psi_mem")), "load_per_core": round((num(d.get("load1")) or 0) / ncpu, 2),
            "free_gb": round(free / (1 << 30), 1) if free is not None else None,
            "agents": agents if isinstance(agents, int) and not isinstance(agents, bool) else None,
            "ncpu": ncpu, "mem_total": total or 0}


def struggle_reasons(sig, th, scale=1.0):
    """The signals over their threshold (scaled: scale < 1 asks "is it calm yet?"), as short phrases."""
    out = []
    v = sig.get("mem_psi")
    if th["mem_psi"] and isinstance(v, (int, float)) and v >= th["mem_psi"] * scale:
        out.append(f"memory pressure {v:g}%")
    v = sig.get("load_per_core")
    if th["load_per_core"] and isinstance(v, (int, float)) and v >= th["load_per_core"] * scale:
        out.append(f"load {v:g} per core")
    v = sig.get("free_gb")
    # calm needs more free memory than the threshold (dividing by the fraction), struggling less
    if th["min_free_gb"] and isinstance(v, (int, float)) and v < th["min_free_gb"] / (scale or 1):
        out.append(f"{v:g} GB of memory free")
    v = sig.get("agents")
    if th["max_agents"] and isinstance(v, int) and v >= th["max_agents"] * scale:
        out.append(f"{v} agents running")
    return out


def update_state(prev, sig, th, now, calm_frac, calm_min):
    """One sample through the hysteresis. prev/return: {"struggling", "since", "calm_since", "why", "ts"}.
    Over any threshold -> struggling now. Struggling, and every signal under calm_frac of its threshold for
    calm_min minutes -> not struggling. In between: unchanged."""
    prev = prev if isinstance(prev, dict) else {}
    hot = struggle_reasons(sig, th)
    st = {"struggling": bool(prev.get("struggling")), "since": prev.get("since"), "calm_since": prev.get("calm_since"),
          "why": hot or prev.get("why") or [], "ts": now}
    if hot:
        if not st["struggling"]:
            st["since"] = now
        st.update(struggling=True, calm_since=None, why=hot)
        return st
    if not st["struggling"]:
        st.update(since=None, calm_since=None, why=[])
        return st
    if struggle_reasons(sig, th, calm_frac):  # better, but not calm yet
        st["calm_since"] = None
        return st
    st["calm_since"] = st["calm_since"] or now
    if now - st["calm_since"] >= calm_min * 60:
        st.update(struggling=False, since=None, calm_since=None, why=[])
    return st


def sample(sb, cfg, home, now=None):
    """Sample this machine, run the hysteresis and save it. Returns (state, signals, thresholds)."""
    now = now or time.time()
    sig = local_signals(sb)
    th = thresholds(cfg, sig["ncpu"], sig["mem_total"])
    path = os.path.join(home, STATE_REL)
    st = update_state(sb.read_json(path, {}), sig, th, now, calm_fraction(cfg), calm_minutes(cfg))
    try:
        write_json(path, st)
    except OSError:
        pass
    return st, sig, th


def write_json(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)


# ---------- T3 environment ids ----------

def env_map(envs, names):
    """{machine name: environmentId} from `t3 environment list --json`, for the machines in BOXES. A linked
    environment is matched by its label (federation links name them after the machine) or by the host in its URL;
    one T3 says can't be reached is left out."""
    out = {}
    for e in envs if isinstance(envs, list) else []:
        if not isinstance(e, dict) or not e.get("environmentId") or e.get("status") not in (None, "reachable"):
            continue
        hosts = {str(e.get("label") or "").strip().lower()}
        for u in e.get("urls") or []:
            m = re.match(r"^[a-z]+://([^/:]+)", str(u))
            if m:
                hosts |= {m.group(1).lower(), m.group(1).lower().split(".")[0]}
        for n, ip in names.items():
            if n.lower() in hosts or ip in hosts:
                out.setdefault(n, str(e["environmentId"]))
    return out


def t3_envs(sb, home, now=None, refresh=False):
    """`t3 environment list --json`, cached ENVS_TTL in ~/.sharedbox/t3-envs.json ([] when T3 isn't there)."""
    now = now or time.time()
    path = os.path.join(home, ENVS_REL)
    c = sb.read_json(path, {}) or {}
    if not refresh and isinstance(c.get("envs"), list) and now - float(c.get("ts") or 0) < ENVS_TTL:
        return c["envs"], c.get("self") or ""
    envs, me = [], ""
    try:
        r = subprocess.run(["t3", "environment", "list", "--json"], capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL)
        envs = json.loads(r.stdout or "[]") if r.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        envs = []
    try:
        base = os.environ.get("T3CODE_HOME") or os.path.join(home, ".t3")
        with open(os.path.join(base, "userdata", "environment-id")) as f:
            me = f.read(100).strip()
    except OSError:
        pass
    if not isinstance(envs, list):
        envs = []
    try:
        write_json(path, {"ts": now, "envs": envs, "self": me})
    except OSError:
        pass
    return envs, me


# ---------- the pick ----------

def choose(here, struggling, peers, th):
    """Where new agent threads should start. peers: [{"name", "score", "signals", "env"}] (score from
    sbmulti.score, env = T3 environmentId or ""). Here, unless here is struggling and a peer has a T3 link, room
    (score > 0) and isn't struggling itself; then the roomiest such peer. Returns (name, peer or None)."""
    if not struggling:
        return here, None
    ok = [p for p in peers if p.get("env") and (p.get("score") or 0) > 0
          and not struggle_reasons(p.get("signals") or {}, th)]
    best = max(ok, key=lambda p: p["score"], default=None)
    return (best["name"], best) if best else (here, None)


def pick(sb, cfg, user, home, now=None, refresh_envs=False):
    """Sample here; when struggling, ask the other machines (in parallel, no SSH) and choose. A dict for --json."""
    import sbmulti
    st, sig, th = sample(sb, cfg, home, now)
    out = {"here": "", "struggling": st["struggling"], "why": st["why"], "signals": sig, "thresholds": th,
           "pick": "", "environmentId": "", "peers": []}
    boxes = sb.boxes(cfg)
    here = sbmulti.self_name_of(sb, boxes)
    out["here"] = out["pick"] = here
    if not st["struggling"] or not enabled(cfg) or len(boxes) < 2:
        return out
    rows, here = sbmulti.survey(sb, cfg, user, home, check_ssh=False)
    envs, _ = t3_envs(sb, home, now, refresh_envs)
    ids = env_map(envs, {r["name"]: r["ip"] for r in rows if not r["here"]})
    peers = [{"name": r["name"], "score": r["score"], "signals": peer_signals(r["data"]) or {},
              "env": ids.get(r["name"], ""), "why": r["why"]} for r in rows if not r["here"]]
    name, best = choose(here, True, peers, th)
    out.update(here=here, pick=name, environmentId=(best or {}).get("env", ""),
               peers=[{k: p[k] for k in ("name", "score", "env", "why")} |
                      {"struggling": struggle_reasons(p["signals"], th)} for p in peers])
    return out


def pick_text(p):
    """`box pick` for people and agents."""
    sig = p["signals"]
    now = (f"memory pressure {sig['mem_psi']:g}%, load {sig['load_per_core']:g} per core, "
           f"{sig['free_gb']:g} GB free, {sig['agents']} agents")
    if not p["struggling"]:
        return f"{p['here']} has room ({now}). Start new agent threads and delegates here."
    lines = [f"{p['here']} is struggling: {', '.join(p['why'])} (now: {now})."]
    if p["pick"] != p["here"]:
        lines.append(f"Start new agent threads and delegates on {p['pick']}: T3 environmentId {p['environmentId']}"
                     " (delegate_task: target.environmentId; t3_thread_launch: environmentId).")
    else:
        lines.append("No other machine has room and a T3 link right now, so new threads start here.")
    for q in p["peers"]:
        state = ("no T3 link from here" if not q["env"] else "busy too: " + ", ".join(q["struggling"])
                 if q["struggling"] else q["why"] or f"room {q['score']}")
        lines.append(f"  {q['name']}: {state}")
    return "\n".join(lines)


# ---------- the hook ----------

def explicit_target(tool, inp):
    """True when the call already names an environment (for create_threads: every thread does)."""
    if tool == "delegate_task":
        return bool((inp.get("target") or {}).get("environmentId"))
    if tool == "t3_thread_launch":
        return bool(inp.get("environmentId"))
    if tool == "create_threads":
        ts = inp.get("threads") or []
        return bool(ts) and all(isinstance(t, dict) and (t.get("target") or {}).get("environmentId") for t in ts)
    return True


def call_key(session, tool, inp):
    return hashlib.sha1(json.dumps([session, tool, inp], sort_keys=True, default=str).encode()).hexdigest()[:20]


def refusal(here, why, peer, env, tool):
    field = {"delegate_task": "target.environmentId", "t3_thread_launch": "environmentId",
             "create_threads": "target.environmentId of each thread"}[tool]
    return (f"{here} is struggling right now ({', '.join(why)}), so new agents should start on {peer}, which has "
            f"room. Call again with {field} \"{env}\". projectId is per machine: leave it out or find the project "
            f"there with t3_project_list. That machine works from its own copy of the project, so push the commits "
            f"the new agent needs first (`box help projects` keeps a project on every machine). A delegate with "
            f"isolation \"shared\" works in this checkout and can't move. If it has to run here, repeat the same "
            f"call unchanged and it will. `box pick` shows the numbers.")


def hook_decide(event, pick_fn, seen, now):
    """The PreToolUse decision. event: the hook's JSON. pick_fn() -> box pick's dict (only called when needed).
    seen: {call key: time refused}, updated in place. Returns a refusal reason, or None to let the call run."""
    tool = str(event.get("tool_name") or "").rsplit("__", 1)[-1]
    inp = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    if tool not in HOOK_TOOLS or explicit_target(tool, inp):
        return None
    for k in [k for k, t in seen.items() if now - t > RETRY_WINDOW]:
        del seen[k]
    key = call_key(event.get("session_id") or "", tool, inp)
    if key in seen:  # refused once, repeated unchanged: the agent decided it has to run here
        del seen[key]
        return None
    p = pick_fn()
    if not p or not p.get("struggling") or p.get("pick") == p.get("here") or not p.get("environmentId"):
        return None
    seen[key] = now
    return refusal(p["here"], p["why"], p["pick"], p["environmentId"], tool)


def run_hook(sb, cfg, user, home, stdin):
    """`box _balance-hook`. Never fails closed: any error lets the call run."""
    try:
        event = json.loads(stdin.read() or "{}")
        if not enabled(cfg) or not isinstance(event, dict):
            return
        path = os.path.join(home, HOOK_REL)
        seen = sb.read_json(path, {}) or {}
        seen = {k: float(v) for k, v in seen.items() if isinstance(v, (int, float))}
        why = hook_decide(event, lambda: pick(sb, cfg, user, home), seen, time.time())
        write_json(path, seen)
        if why:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": why}}))
    except Exception:  # noqa: BLE001 - a broken hook must never stop an agent from starting a thread
        return


def add_parsers(s, sb, cfg, user, home):
    """The argparse hook lib/box calls: `box pick` and `box _balance-hook`."""
    import sys
    x = s.add_parser("pick", help="is this machine struggling, and where new agent threads and delegates should start")
    x.add_argument("--json", action="store_true")
    x.add_argument("--refresh", action="store_true", help="read T3's linked machines again (they're kept 6 hours)")

    def pick_fn(a):
        p = pick(sb, cfg, user, home, refresh_envs=a.refresh)
        print(json.dumps(p) if a.json else pick_text(p))
    x.set_defaults(fn=pick_fn)
    s.add_parser("_balance-hook").set_defaults(fn=lambda a: run_hook(sb, cfg, user, home, sys.stdin))
