"""Agent balancing: is this machine struggling, which T3 links it has, and `box pick`.

  box pick [--json]       where a new agent session should start now (with the T3 environmentId of that machine), and
                          whether this machine is struggling

lib/sbplace.py places every session an agent starts (the PreToolUse hook, `box balance`) with these signals.

Why a hook and not a T3 setting (docs/multibox.md, "Agent balancing"): T3 has no server-side setting for the machine
new threads start on. Its own load balancing (Settings > Environments > Load balancing) is a client setting kept in
the browser or desktop app, off by default, and only applies to threads a person starts in a project that exists on
several machines. What treehouse can own is the agents: every thread or delegate an agent starts goes through a T3
tool, and Claude Code lets a hook see and rewrite each call before it runs.

"Struggling" (struggle_reasons) is any of, with thresholds from sharedbox.conf:
  disk stalls       /proc/pressure/io full avg60 >= sbmulti.DISK_FULL_PSI (%): all active work waiting on disk
  memory pressure   /proc/pressure/memory some avg60 >= BALANCE_MEM_PSI (%): tasks stall waiting for memory
  load per core     load5 / cores >= BALANCE_LOAD_PER_CORE: more runnable work than cores (5-minute average:
                    load1 jumps with every test run that starts or ends)
  free memory       MemAvailable < BALANCE_MIN_FREE_GB (auto: 10% of RAM, at least 2 GB): a new agent's tests and
                    builds would push someone into reclaim
  agents            agent processes (claude/codex/opencode, every account) >= BALANCE_MAX_AGENTS (auto: 3 per core)
Hysteresis (update_state): a machine starts struggling on the first sample over any threshold, and only stops after
every signal has stayed under BALANCE_CALM (a fraction of its threshold) for BALANCE_CALM_MIN minutes, so the answer
doesn't flap while load hovers at a threshold. The state is per account (~/.sharedbox/balance.json): each account
samples when its agents ask, so a state older than the calm window, from before a reboot or from a clock that went
back is dropped and the current sample is judged alone. Reasons always describe the current numbers.

Stdlib only. Pure functions (signals in, decisions out) so the thresholds and hysteresis are unit-tested
without /proc, the network or T3.
"""

import fcntl
import json
import os
import re
import subprocess
import time

STATE_REL = os.path.join(".sharedbox", "balance.json")
ENVS_REL = os.path.join(".sharedbox", "t3-envs.json")
ENVS_TTL = 300            # linked machines and whether each answers: read again after 5 minutes (~2 s, only while
                          # this machine is struggling); a failed read is never cached
HOOK_MATCHER_OLD = r"mcp__.*__(delegate_task|t3_thread_launch)"
HOOK_MATCHER = r"mcp__.*__(delegate_task|t3_thread_launch|create_threads)"      # lib/sbplace.py TOOLS
BOOT_ID = "/proc/sys/kernel/random/boot_id"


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
    """This machine's numbers: {mem_psi, psi_io_full, load_per_core, free_gb, agents, ncpu, mem_total}. Reads /proc only."""
    b = sb.box_load()
    ncpu = b["ncpu"] or 1
    return {"psi_io_full": b.get("psi_io_full"),
            "mem_psi": round(b["psi_mem"], 1), "load_per_core": round(b["loadavg"][1] / ncpu, 2),
            "free_gb": round(b["mem_avail"] / (1 << 30), 1), "agents": sb.agent_sessions(),
            "ncpu": ncpu, "mem_total": b["mem_total"]}


def peer_signals(d):
    """The same numbers from a peer's /api/box answer (any field may be missing or odd: machines on an older treehouse
    leave out memory pressure and agents, which are then not judged; free memory then comes from the used
    percentage; load1 stands in for load5). None when it isn't an answer at all."""
    def num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
    if not isinstance(d, dict) or not num(d.get("ncpu")):
        return None
    ncpu = num(d["ncpu"])
    total, free, mem = num(d.get("mem_total_b")), num(d.get("mem_avail_b")), num(d.get("mem"))
    if free is None and total and mem is not None:
        free = total * (1 - mem / 100)
    agents = d.get("agents")
    load = num(d.get("load5"))
    load = num(d.get("load1")) if load is None else load
    return {"psi_io_full": num(d.get("psi_io_full")),
            "mem_psi": num(d.get("psi_mem")), "load_per_core": round((load or 0) / ncpu, 2),
            "free_gb": round(free / (1 << 30), 1) if free is not None else None,
            "agents": agents if isinstance(agents, int) and not isinstance(agents, bool) else None,
            "ncpu": ncpu, "mem_total": total or 0}


def struggle_reasons(sig, th, scale=1.0):
    """The signals over their threshold (scaled: scale < 1 asks "is it calm yet?"), as short phrases."""
    import sbmulti
    out = []
    v = sig.get("psi_io_full")
    if isinstance(v, (int, float)) and v >= sbmulti.DISK_FULL_PSI * scale:
        out.append(f"all active work waiting on disk {v:g}% of the time")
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


def update_state(prev, sig, th, now, calm_frac, calm_min, boot=""):
    """One sample through the hysteresis. prev/return: {"struggling", "since", "calm_since", "why", "ts", "boot"}.
    Over any threshold -> struggling now. Struggling, and every signal under calm_frac of its threshold for
    calm_min minutes -> not struggling. In between: still struggling. A previous state older than the calm window,
    from another boot, or from the future (the clock went back) is dropped: the current sample is judged alone.
    "why" always describes the current numbers."""
    prev = prev if isinstance(prev, dict) else {}
    window = max(calm_min * 60, 60)
    ts, calm_since = prev.get("ts"), prev.get("calm_since")
    if (not isinstance(ts, (int, float)) or now - ts > window or ts > now + 60
            or (boot and prev.get("boot") and prev["boot"] != boot)
            or (isinstance(calm_since, (int, float)) and calm_since > now + 60)):
        prev = {}
    out = {"struggling": False, "since": None, "calm_since": None, "why": [], "ts": now, "boot": boot}
    hot = struggle_reasons(sig, th)
    since = prev.get("since") if prev.get("struggling") and isinstance(prev.get("since"), (int, float)) else now
    if hot:
        return {**out, "struggling": True, "since": since, "why": hot}
    if not prev.get("struggling"):
        return out
    near = struggle_reasons(sig, th, calm_frac)
    if near:  # under the limits, but not by enough yet
        return {**out, "struggling": True, "since": since, "why": [r + " (near its limit)" for r in near]}
    calm_since = calm_since if isinstance(calm_since, (int, float)) else now
    if now - calm_since >= calm_min * 60:
        return out
    return {**out, "struggling": True, "since": since, "calm_since": calm_since,
            "why": [f"back under its limits for {int((now - calm_since) // 60)} of {calm_min:g} minutes"]}


def boot_id():
    try:
        with open(BOOT_ID) as f:
            return f.read(64).strip()
    except OSError:
        return ""


def sample(sb, cfg, home, now=None):
    """Sample this machine, run the hysteresis and save it. Returns (state, signals, thresholds)."""
    now = now or time.time()
    sig = local_signals(sb)
    th = thresholds(cfg, sig["ncpu"], sig["mem_total"])
    path = os.path.join(home, STATE_REL)
    st = update_state(sb.read_json(path, {}), sig, th, now, calm_fraction(cfg), calm_minutes(cfg), boot_id())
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

def env_map(envs, names, claims=None):
    """{machine name: environmentId} from `t3 environment list --json`, for the machines in BOXES. A linked
    environment is matched by its label (federation links name them after the machine) or by the host in its URL;
    one T3 says can't be reached is left out, and one that has to be linked again: refused there or its credential
    lost (T3 still calls that one reachable). claims: {environmentId: (machine, whether new sessions go to it)} as the
    machines say themselves; it beats label and address, which can lead to a T3 on another machine."""
    out, claims = {}, claims or {}
    told = {n for n, first in claims.values() if first}
    for e in envs if isinstance(envs, list) else []:
        if not isinstance(e, dict) or not e.get("environmentId") or e.get("status") not in (None, "reachable") \
                or "link it again" in str(e.get("lastError")).lower():
            continue
        if e["environmentId"] in claims:
            name, first = claims[e["environmentId"]]
            if first and name in names:
                out.setdefault(name, str(e["environmentId"]))
            continue
        hosts = {str(e.get("label") or "").strip().lower()}
        for u in e.get("urls") or []:
            m = re.match(r"^[a-z]+://([^/:]+)", str(u))
            if m:
                hosts |= {m.group(1).lower(), m.group(1).lower().split(".")[0]}
        for n, ip in names.items():
            if n not in told and (n.lower() in hosts or ip in hosts):
                out.setdefault(n, str(e["environmentId"]))
    return out


def t3_envs(sb, home, now=None, refresh=False, run=None):
    """`t3 environment list --json`, cached ENVS_TTL in ~/.sharedbox/t3-envs.json. A failed read is not cached: the
    last good list is used (or [] when there's none) and the next call tries again. run: injectable for tests."""
    now = now or time.time()
    path = os.path.join(home, ENVS_REL)
    c = sb.read_json(path, {}) or {}
    cached = c.get("envs") if isinstance(c.get("envs"), list) else None
    if not refresh and cached is not None and 0 <= now - float(c.get("ts") or 0) < ENVS_TTL:
        return cached, c.get("self") or ""
    try:
        r = (run or subprocess.run)(["t3", "environment", "list", "--json"], capture_output=True, text=True,
                                    timeout=20, stdin=subprocess.DEVNULL)
        envs = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        envs = None
    if not isinstance(envs, list):
        return cached or [], c.get("self") or ""
    me = ""
    try:
        base = os.environ.get("T3CODE_HOME") or os.path.join(home, ".t3")
        with open(os.path.join(base, "userdata", "environment-id")) as f:
            me = f.read(100).strip()
    except OSError:
        pass
    try:
        write_json(path, {"ts": now, "envs": envs, "self": me})
    except OSError:
        pass
    return envs, me


# ---------- the pick ----------

def peer_reasons(cfg, sig):
    """Why a peer is struggling, judged by its own size (free memory and agent limits depend on RAM and cores)."""
    sig = sig or {}
    return struggle_reasons(sig, thresholds(cfg, sig.get("ncpu") or 1, sig.get("mem_total") or 0))


def unfit(cfg, data, disk_free):
    """Why a machine with these numbers takes no new sessions from elsewhere, or "". Nothing about who keeps it busy."""
    if data.get("maintenance") is True:
        return "it is in maintenance"
    import sbmulti
    disk = sbmulti.disk_reason(data, disk_free)
    if disk:
        return disk
    return "it is busy past its limits" if peer_reasons(cfg, peer_signals(data)) else ""


def pick(sb, cfg, user, home, now=None, refresh_envs=False):
    """Where a new agent session should start now, by the same numbers and rule as the hook (lib/sbplace.py), but
    without looking at a particular project. A dict for --json."""
    import sbmulti
    import sbplace
    now = now or time.time()
    st, sig, th = sample(sb, cfg, home, now)
    w = sbplace.World(sb, cfg, user, home)
    here = w.here()
    out = {"here": here, "struggling": st["struggling"], "why": st["why"], "signals": sig, "thresholds": th,
           "pick": here, "environmentId": "", "room": None, "peers": []}
    if not enabled(cfg) or len(w.boxes) < 2:
        return out
    if refresh_envs:
        t3_envs(sb, home, now, True)
    rows, envs = w.numbers(here, []), w.envs()
    room = sbplace.rooms([r for r in rows if r["data"]], w.speeds(), sbplace.pending(sbplace.sent(home), now),
                         sbmulti.PENDING_CORES, here, now)
    source = next((r["data"] for r in rows if r["name"] == here), {})
    for r in rows:
        if r["name"] != here:
            data = r["data"] or {}
            why = "doesn't answer" if not data else "in maintenance" if data.get("maintenance") is True else ""
            if not why:
                why = sbmulti.transfer_reason(source, data, bulk=False, now=now)
            out["peers"].append({"name": r["name"], "score": room.get(r["name"], 0.0), "env": envs.get(r["name"], ""),
                                 "why": why,
                                 "struggling": peer_reasons(cfg, peer_signals(r["data"]))})
    fit = {p["name"] for p in out["peers"] if p["env"] and not p["why"] and not p["struggling"]}
    to = sbplace.choose(here, room, fit, st["struggling"])
    return {**out, "room": room.get(here), "pick": to, "environmentId": envs.get(to, "") if to != here else ""}


def pick_text(p):
    """`box pick` for people and agents."""
    sig = p["signals"]
    now = (f"memory pressure {sig['mem_psi']:g}%, load {sig['load_per_core']:g} per core, "
           f"{sig['free_gb']:g} GB free, {sig['agents']} agents")
    state = f"is struggling: {', '.join(p['why'])}" if p["struggling"] else "has room" if p["room"] is None else f"room {p['room']:g}"
    lines = [f"{p['here']}: {state} (now: {now})."]
    if p["pick"] != p["here"]:
        lines.append(f"Start new agent threads and delegates on {p['pick']}: T3 environmentId {p['environmentId']}"
                     " (t3_thread_launch: environmentId; delegate_task: target.environmentId, with isolation "
                     "\"worktree\" for its own checkout). Claude Code and Codex do this by themselves (`box balance`).")
    else:
        lines.append("Start new agent threads and delegates here.")
    for q in p["peers"]:
        lines.append(f"  {q['name']}: " + (q["why"] or ("no T3 link from here" if not q["env"] else "busy: " + ", ".join(
            q["struggling"]) if q["struggling"] else f"room {q['score']:g}")))
    return "\n".join(lines)


def iso_time(v):
    """'2027-01-02T04:40:05.151Z' as a time, 0 when it isn't one."""
    import calendar
    try:
        return calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def locked_store(path):
    """store(fn): read-modify-write of the JSON object at `path` under an exclusive flock, so hooks of
    several sessions at once never lose each other's entries."""
    def store(fn):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                with open(path) as f:
                    seen = json.load(f)
            except (OSError, ValueError):
                seen = {}
            seen = seen if isinstance(seen, dict) else {}
            r = fn(seen)
            write_json(path, seen)
            return r
        finally:
            os.close(fd)
    return store


def add_parsers(s, sb, cfg, user, home):
    """The argparse hook lib/sbboxcli.py calls: `box pick` (`box balance` and the hook are lib/sbplace.py)."""
    x = s.add_parser("pick", help="where new agent threads and delegates should start, and whether this machine is struggling")
    x.add_argument("--json", action="store_true")
    x.add_argument("--refresh", action="store_true", help="read T3's linked machines again now (kept 5 minutes)")

    def pick_fn(a):
        p = pick(sb, cfg, user, home, refresh_envs=a.refresh)
        print(json.dumps(p) if a.json else pick_text(p))
    x.set_defaults(fn=pick_fn)
