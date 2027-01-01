"""The smart janitor's rules: what agents and their tools left running, and whether it may go.

treehouse already cleans files (lib/sbclean.py, lib/sbweekly.py), puts T3 to sleep and stops idle databases
(lib/sbdbidle.py). This covers what those don't: processes. When an agent session ends, what it started in the
background (dev servers, ssh connections, browsers, watchers, test runners) keeps running, holding memory and
ports until the next reboot; containers left by a killed `docker run`; zombie processes piling up under a
container with no init; stuck checks.

How it decides (fixed rules, no AI judgement; lib/sharedbox-janitor `sweep` runs it every 2 minutes as root):
  - Three answers. NEVER: not touched and not shown. FLAG: shown to the account (`box janitor`, the dashboard), never
    acted on by itself. AUTO: may be stopped, but only with proof, after a waiting time, and only when the owner
    turned acting on (JANITOR_MODE=act); until then it is reported as "would stop".
  - Proof means DEAD: whatever started it is gone. T3 starts every agent session in its own systemd scope
    (t3code-<provider>-<id>.scope), and whatever the agent starts stays filed under that scope even after the agent
    exits. A scope whose agent is gone (no agent process in it, no process T3 started directly, none T3 lists as
    its own) holds only leftovers. A job container whose `docker run` client is gone is a leftover too.
  - It must stay dead for JANITOR_LEFTOVER_MIN (30) minutes and use no CPU; one that listens on a port waits until
    nobody connected for JANITOR_SERVER_IDLE_HOURS (2). Anything that might be in use by a person is only flagged:
    a terminal, tmux/screen, an editor, a database, a process using CPU, one whose sockets it can't see.
  - Unknown counts as needed: anything it can't read is kept.
  - Only scopes of treehouse's accounts, never a `box serve` server, T3, a database or container the account runs
    on purpose, a running agent, an SSH login, or anything on the account's keep list
    (~/.config/treehouse/keep-running: a scope, container or process name per line).

The census takes the /proc root as an argument and the decisions are pure functions of what it read, so
tests/test_sweep.py runs every rule on made-up machines without root.
Stdlib only.
"""

from collections import Counter
import hashlib
import os
import re
import time

import sbagents
import sbrunning

SUBREAPERS = ("systemd",)          # a user's systemd manager adopts what dead agents leave behind
USER_SLICE_RE = re.compile(r"^/user\.slice/user-(\d+)\.slice(/.*)?$")
DOCKER_SCOPE_RE = re.compile(r"^docker-([0-9a-f]{64})\.scope$")
USER_MANAGER_RE = re.compile(r"^user@\d+\.service$")
T3_UNITS = ("sb-t3.service", "t3code.service")
# in a dead scope these make it "maybe someone uses it": a terminal multiplexer someone may attach to, an editor
# with unsaved work. Never stopped by a rule; shown so a person decides.
PERSONAL_RE = re.compile(r"^(tmux.*|screen|SCREEN|vim|vi|nvim|nano|emacs.*|hx|helix|micro|kak|mc|zellij)$")
MAX_FDS = 4096                     # per process, when looking for sockets and deleted files
HZ = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
SERVICE_IO_BPS = 8192              # About one MiB per two-minute check. Tolerate small log/heartbeat writes.
BUSY_PCT = 0.5                     # scope CPU above this (% of one core, between two passes) = still working
MAX_GAP = 600                      # passes further apart than this (the timer stopped): can't tell, counts as busy
# T3 providers whose agent process lib/sbagents.py recognises by name. A scope of any other provider (acp, new ones)
# is never AUTO: if T3 restarted, its agent may still be running there unrecognised.
AUTO_PROVIDERS = ("claude", "codex", "opencode", "gemini")


def settings(cfg):
    """The janitor's settings from sharedbox.conf, with safe fallbacks for anything unparseable."""
    def num(key, default, lo, hi):
        try:
            v = float(str(cfg.get(key, default)).strip())
        except ValueError:
            return default
        return min(max(v, lo), hi)
    mode = str(cfg.get("JANITOR_MODE") or "report").strip().lower()
    return {"mode": mode if mode in ("report", "act", "off") else "report",
            "leftover_min": num("JANITOR_LEFTOVER_MIN", 30, 10, 7 * 1440),
            "server_idle_h": num("JANITOR_SERVER_IDLE_HOURS", 2, 0.5, 30 * 24),
            "check_quiet_min": num("JANITOR_CHECK_QUIET_MIN", 30, 10, 7 * 1440),
            "zombie_min": num("JANITOR_ZOMBIE_MIN", 10, 2, 7 * 1440),
            "job_orphan_min": num("JANITOR_JOB_ORPHAN_MIN", 15, 5, 7 * 1440),
            "deleted_mb": num("JANITOR_DELETED_MB", 512, 16, 1 << 20),
            "hackathon": str(cfg.get("HACKATHON", "")) == "1"}


# ---------- census: one read of /proc ----------

def _read(path, n=1 << 16, binary=False):
    try:
        with open(path, "rb") as f:
            data = f.read(n)
    except OSError:
        return None
    return data if binary else data.decode(errors="replace")


def read_procs(uids, proc="/proc"):
    """{pid: rec} for every process in the cgroup slice of one of `uids` (its container processes included, whatever
    uid they run as inside). rec: pid, ppid, uid (whose slice), puid (the process's own uid), comm, state, tty,
    start (ticks after boot), cpu (ticks), rss (bytes), cg (cgroup path), unit (its scope or service), argv."""
    out = {}
    try:
        names = os.listdir(proc)
    except OSError:
        return out
    for name in names:
        if not name.isdigit():
            continue
        cg = _read(f"{proc}/{name}/cgroup", 4096)
        if not cg:
            continue
        path = next((ln[3:] for ln in cg.splitlines() if ln.startswith("0::")), "")
        m = USER_SLICE_RE.match(path)
        if not m or int(m.group(1)) not in uids:
            continue
        st = _read(f"{proc}/{name}/stat", 4096)
        if not st or ")" not in st:
            continue
        try:
            comm = st[st.index("(") + 1:st.rindex(")")]
            f = st[st.rindex(")") + 2:].split()
            rec = {"pid": int(name), "ppid": int(f[1]), "state": f[0], "tty": int(f[4]),
                   "cpu": int(f[11]) + int(f[12]), "start": int(f[19]), "rss": int(f[21]) * PAGE,
                   # with what its finished children used: a loop doing its work in short-lived children counts
                   "cpu_all": int(f[11]) + int(f[12]) + int(f[13]) + int(f[14])}
        except (ValueError, IndexError):
            continue
        status = _read(f"{proc}/{name}/status", 8192) or ""
        puid, nspid = None, ""
        for ln in status.splitlines():
            if ln.startswith("Uid:"):
                try:
                    puid = int(ln.split()[1])
                except (IndexError, ValueError):
                    pass
            elif ln.startswith("NSpid:"):
                nspid = ln.split()[-1] if len(ln.split()) > 1 else ""
        raw = _read(f"{proc}/{name}/cmdline", 4096, binary=True) or b""
        rec.update(uid=int(m.group(1)), puid=puid, comm=comm, cg=path, unit=unit_of(path),
                   argv=[a.decode(errors="replace") for a in raw.split(b"\0") if a][:32],
                   nsinit=nspid == "1" and rec["pid"] != 1)
        out[rec["pid"]] = rec
    return out


def unit_of(cg):
    """The scope or service a cgroup path belongs to: its first .scope/.service below the account's slice,
    user@UID.service walked through (sbrunning._unit_of, on a path string)."""
    for part in cg.split("/")[3:]:
        if part.endswith((".service", ".scope")) and not USER_MANAGER_RE.match(part):
            return part
    return ""


def tcp_table(proc="/proc"):
    """{socket inode: (state hex, local port, remote ip hex)} of the network namespace /proc/net shows (root's: the
    machine's own). None if the table is unreadable, malformed or incomplete."""
    out = {}
    for fam in ("tcp", "tcp6"):
        text = _read(f"{proc}/net/{fam}", 8 << 20)
        if not text or len(text) >= 8 << 20 or "local_address" not in text.partition("\n")[0]:
            return None
        for ln in text.splitlines()[1:]:
            p = ln.split()
            if len(p) < 10:
                return None
            try:
                out[int(p[9])] = (p[3], int(p[1].rsplit(":", 1)[1], 16), p[2].rsplit(":", 1)[0])
            except (ValueError, IndexError):
                return None
    return out


class TcpIndex:
    """One immutable observation shared by all listeners and accounts during a pass."""

    def __init__(self, table):
        self.inodes = table
        self.clients = Counter(port for state, port, _ in table.values() if state == "01")


def tcp_snapshot(proc="/proc"):
    rows = tcp_table(proc)
    return TcpIndex(rows) if rows is not None else None


def fd_facts(pid, proc="/proc", deleted=False):
    """({socket inodes}, [(path, bytes)] of deleted files still open (with deleted=True), complete?)."""
    socks, gone = set(), []
    d = f"{proc}/{pid}/fd"
    try:
        fds = os.listdir(d)
    except OSError:
        return socks, gone, False
    complete = len(fds) <= MAX_FDS
    for fd in fds[:MAX_FDS]:
        try:
            target = os.readlink(f"{d}/{fd}")
        except OSError:
            complete = False
            continue
        if target.startswith("socket:["):
            try:
                socks.add(int(target[8:-1]))
            except ValueError:
                complete = False
        elif deleted and target.endswith(" (deleted)") and target.startswith("/") \
                and not target.startswith(("/memfd:", "/dev/")):
            try:
                st = os.stat(f"{d}/{fd}")
            except OSError:
                continue
            gone.append((target[:-10], st.st_blocks * 512))
    return socks, gone, complete


def netns(pid, proc="/proc"):
    try:
        return os.readlink(f"{proc}/{pid}/ns/net")
    except OSError:
        return None


def boot_time(proc="/proc"):
    for ln in (_read(f"{proc}/stat") or "").splitlines():
        if ln.startswith("btime "):
            return int(ln.split()[1])
    return 0


def boot_id(proc="/proc"):
    return (_read(f"{proc}/sys/kernel/random/boot_id") or "").strip()


def t3_known(home, uid):
    """{(pid, start ticks)} of the agent processes the account's T3 lists as its own
    (~/.t3/userdata/provider-processes/*.json, read as root: regular files owned by the account, never a link)."""
    out = set()
    base = os.path.join(".t3", "userdata", "provider-processes")
    try:
        names = os.listdir(os.path.join(home, base))
    except OSError:
        return out
    import json
    for n in names[:64]:
        if not n.endswith(".json"):
            continue
        raw = sbrunning._read_owned(home, [*base.split("/"), n], uid)
        try:
            d = json.loads(raw) if raw else {}
        except ValueError:
            continue
        for p in (d.get("processes") or []) if isinstance(d, dict) else []:
            if not isinstance(p, dict):
                continue
            try:
                out.add((int(p.get("pid")), int(str(p.get("startTime") or "").rsplit(":", 1)[-1])))
            except (TypeError, ValueError):
                continue
    return out


def container_labels(home, cid, uid):
    """A rootless container's labels and image from its own files in the account's home (read as root, every step
    owned by the account), or {}."""
    import json
    if not re.fullmatch(r"[0-9a-f]{64}", cid or ""):
        return {}
    raw = sbrunning._read_owned(home, [".local", "share", "docker", "containers", cid, "config.v2.json"], uid)
    try:
        c = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    conf = c.get("Config") if isinstance(c, dict) and isinstance(c.get("Config"), dict) else {}
    labels = conf.get("Labels") if isinstance(conf.get("Labels"), dict) else {}
    name = str(c.get("Name") or "").lstrip("/") if isinstance(c, dict) else ""
    state = c.get("State") if isinstance(c, dict) and isinstance(c.get("State"), dict) else {}
    return {"labels": {str(k): str(v) for k, v in labels.items()}, "image": sbrunning.clean(conf.get("Image"), 120),
            "name": name if sbrunning.NAME_RE.match(name) else "", "started": docker_time(state.get("StartedAt"))}


def docker_time(s):
    """Docker's RFC 3339 time (nanoseconds, Z) -> epoch seconds; 0 if unparseable."""
    import datetime
    try:
        return datetime.datetime.strptime(str(s or "").split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0.0


# ---------- facts per account (what the rules look at) ----------

class ProcessIndex:
    """Group a single census by account, keeping parent and child links across slices."""

    def __init__(self, procs):
        self.all = procs
        self.by_uid = {}
        self.children = {}
        for p in procs.values():
            self.by_uid.setdefault(p["uid"], {})[p["pid"]] = p
            self.children.setdefault(p["ppid"], []).append(p["pid"])


def user_managers(procs, uid):
    """The account's own systemd manager (user@UID.service/init.scope): it adopts what a dead agent leaves behind.
    If it can't be found, nothing looks orphaned (every outside parent then counts as T3 starting it)."""
    return {p["pid"] for p in procs.values() if p["uid"] == uid and p["comm"] in SUBREAPERS
            and p["cg"].endswith(f"/user@{uid}.service/init.scope")}


def scope_facts(procs, uid, known=frozenset(), tcp=None, host_ns=None, proc="/proc"):
    """[fact] for every T3 agent-session scope of `uid`: {unit, provider, key, pids, alive, why_alive, ...}.
    alive: the agent is still there (an agent process in the scope, a process whose parent is outside it and isn't
    the account's systemd manager, i.e. T3 started it directly, or a process T3 lists as its own)."""
    by_unit = {}
    for p in procs.values():
        if p["uid"] == uid:
            by_unit.setdefault(p["unit"], []).append(p)
    managers = user_managers(procs, uid)
    out = []
    for unit, members in by_unit.items():
        provider = sbagents.t3_scope_provider(unit)
        if not provider:
            continue
        pids = {p["pid"] for p in members}
        why = []
        for p in members:
            if sbagents.which(p["comm"], p["argv"]):
                why.append(f"agent:{p['pid']}")
            if p["ppid"] not in pids and p["ppid"] not in managers and p["ppid"] > 1:
                why.append(f"started-by-t3:{p['pid']}")
            if (p["pid"], p["start"]) in known:
                why.append(f"t3-lists:{p['pid']}")
        f = {"unit": unit, "provider": provider, "uid": uid, "pids": sorted(pids),
             "key": f"{uid}:{unit}:{min(p['start'] for p in members)}",
             "alive": bool(why), "why_alive": why[:4],
             "cpu": sum(p["cpu"] for p in members), "rss": sum(p["rss"] for p in members),
             "ticks": {f"{p['pid']}:{p['start']}": p.get("cpu_all", p["cpu"]) for p in members},
             "comms": _comm_list(members), "since": min(p["start"] for p in members),
             "tty": any(p["tty"] for p in members),
             "personal": sorted({p["comm"] for p in members if PERSONAL_RE.match(p["comm"])}),
             "database": sorted({p["comm"] for p in members if sbrunning.DB_RE.search(p["comm"])}),
             "orphaned_agent": [p["pid"] for p in members if sbagents.which(p["comm"], p["argv"])
                                and (p["ppid"] in managers or p["ppid"] <= 1)]}
        if not f["alive"]:
            f.update(_net(members, tcp, host_ns, proc) if tcp is not None else {"net_known": False})
        out.append(f)
    return out


def _comm_list(members):
    seen = {}
    for p in members:
        seen[p["comm"]] = seen.get(p["comm"], 0) + p["rss"]
    return [sbrunning.clean(c, 16) for c, _ in sorted(seen.items(), key=lambda kv: -kv[1])][:5]


def _net(members, tcp, host_ns, proc):
    """{ports: [listening], clients: n established to them, net_known: could every socket be seen}."""
    inodes, known = set(), True
    for p in members:
        s, _, complete = fd_facts(p["pid"], proc)
        inodes |= s
        known = known and complete
        if not host_ns or netns(p["pid"], proc) != host_ns:
            known = False
    # A missing inode may be a Unix client, UDP traffic, or a connection that
    # changed between the census and fd reads. None proves a quiet listener.
    index = tcp if isinstance(tcp, TcpIndex) else TcpIndex(tcp)
    sockets = [index.inodes[i] for i in inodes if i in index.inodes]
    ports = sorted({port for state, port, _ in sockets if state == "0A"})
    known = (known and len(sockets) == len(inodes) and len(ports) <= 20
             and all(state in ("01", "0A") for state, _, _ in sockets))
    clients = sum(index.clients[port] for port in ports)
    # Its own open connections may serve someone elsewhere.
    outbound = sum(1 for state, _, _ in sockets if state == "01")
    return {"ports": ports[:20], "clients": clients, "outbound": outbound, "net_known": known}


def zombie_facts(procs, uid, boot, now, index=None):
    """[{parent pid, parent comm, count, oldest age (s), container: parent is a container's first process}]"""
    groups = {}
    for p in procs.values():
        if p["uid"] == uid and p["state"] == "Z":
            groups.setdefault(p["ppid"], []).append(p)
    out = []
    for ppid, zs in groups.items():
        parent = (index.all if index else procs).get(ppid)
        ages = [now - (boot + z["start"] / HZ) for z in zs]
        out.append({"ppid": ppid, "pstart": parent["start"] if parent else 0,
                    "pcomm": sbrunning.clean(parent["comm"], 16) if parent else "?",
                    "count": len(zs), "age": max(ages), "puid": parent["puid"] if parent else None,
                    "container": bool(parent and DOCKER_SCOPE_RE.match(parent["unit"]) and parent["nsinit"]),
                    "unit": parent["unit"] if parent else ""})
    return out


def check_facts(procs, uid, classify, index=None):
    """[{pid, start, label, tree cpu, state, unit}] for heavy checks (tests, builds, type checks) of `uid`."""
    index = index or ProcessIndex(procs)
    out = []
    for p in procs.values():
        if p["uid"] != uid or p["state"] == "Z" or p["puid"] is None or p["puid"] != uid:
            continue
        label = classify(p["argv"]) if p["argv"] else None
        if not label:
            continue
        parent = index.all.get(p["ppid"])
        if parent and parent["uid"] == uid and classify(parent["argv"] or []):
            continue  # the outermost check stands for its children
        total, todo, seen = 0, [p["pid"]], set()
        while todo:
            q = todo.pop()
            if q in seen or q not in index.all:
                continue
            seen.add(q)
            total += index.all[q]["cpu"]
            todo += index.children.get(q, [])
        out.append({"pid": p["pid"], "start": p["start"], "label": sbrunning.clean(label, 40), "cpu": total,
                    "state": p["state"], "unit": p["unit"]})
    return out


# ---------- the rules (pure) ----------

def item_id(rule, uid, key):
    return hashlib.sha1(f"{rule}|{uid}|{key}".encode()).hexdigest()[:8]


def _item(rule, verdict, uid, key, what, why, **kw):
    return dict({"id": item_id(rule, uid, key), "rule": rule, "verdict": verdict, "uid": uid, "key": key,
                 "what": what, "why": why}, **kw)


def keep_match(keep, *names):
    return any(n and n in keep for n in names)


def scope_cpu(ticks, prev, now):
    """CPU the scope used since the last pass, in % of one core, counting only processes there both times (one
    that exited must not hide the others' work). None = can't tell (first pass, a long gap, or processes came or
    went: something happened, so it counts as busy)."""
    last, ts = prev.get("ticks"), prev.get("ts")
    if not isinstance(last, dict) or not isinstance(ts, (int, float)) or not 0 < now - ts <= MAX_GAP:
        return None
    if set(last) != set(ticks) or any(not isinstance(last[k], int) or ticks[k] < last[k] for k in ticks):
        return None
    used = sum(max(0, ticks[k] - int(last[k] or 0)) for k in ticks)
    return used / HZ / (now - ts) * 100


def _service_io(members, proc):
    """Use one counter sample per eligible process, never open its files or walk its project."""
    totals = {"io_bytes": 0, "io_chars": 0}
    for member in members:
        data = _read(f"{proc}/{member['pid']}/io", 4096)
        if not data:
            return None
        values = {}
        for line in data.splitlines():
            key, _, value = line.partition(":")
            if key in ("read_bytes", "write_bytes", "rchar", "wchar"):
                value = value.strip()
                if key in values or not value.isdecimal() or len(value) > 20:
                    return None
                values[key] = int(value)
        if len(values) != 4:
            return None
        totals["io_bytes"] += values["read_bytes"] + values["write_bytes"]
        totals["io_chars"] += values["rchar"] + values["wchar"]
    return totals


def service_advice(uid, home, procs, containers, keep, previous, now, cfg, tcp, host_ns, boot, proc="/proc"):
    """Private, report-only observations. No service here becomes an actionable sweep item.
    Reuse the process census and only inspect sockets of this account's eligible listeners."""
    import json
    import sbdbidle
    if cfg["mode"] == "off" or cfg["hackathon"] or keep is None or not host_ns or not boot:
        return {}
    by_unit, projects = {}, set()
    for p in procs.values():
        if p["uid"] != uid:
            continue
        unit = p["unit"]
        if sbagents.which(p["comm"], p["argv"]):
            try:
                projects.add(sbagents.encode_path(os.readlink(f"{proc}/{p['pid']}/cwd")))
            except OSError:
                return {}  # a running agent with no known project
        if DOCKER_SCOPE_RE.fullmatch(unit) or re.fullmatch(r"sb-[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}\.service", unit):
            by_unit.setdefault(unit, []).append(p)
    by_id = {c["cid"]: c for c in containers}
    records = {}
    for unit, members in sorted(by_unit.items()):
        if (unit in T3_UNITS or sbrunning.SYSTEM_UNITS.match(unit) or len(members) > 128 or
                any(p["state"] == "Z" or p["tty"] or p["start"] <= 0 for p in members)):
            continue
        docker = DOCKER_SCOPE_RE.fullmatch(unit)
        kind, reason = "server", "Review this idle server."
        if docker:
            c = by_id.get(docker[1])
            if not c or not sbrunning.NAME_RE.fullmatch(c["name"]) or not 0 < c["started"] <= now:
                continue
            name, labels = c["name"], c["labels"]
            if (keep_match(keep, name, unit) or labels.get("treehouse.job") or
                    any(labels.get(k) for k in sbdbidle.GROUP_LABELS)):
                continue  # only a standalone container has an unambiguous restart command
            raw = sbrunning._read_owned(home, [".local", "share", "docker", "containers",
                                               c["cid"], "hostconfig.json"], uid)
            try:
                host = json.loads(raw) if raw else None
            except ValueError:
                continue
            if not isinstance(host, dict) or sbdbidle.protected_container(host, labels):
                continue
            leader = next((p for p in members if p.get("nsinit")), None)
            if not leader or netns(leader["pid"], proc) in (None, host_ns):
                continue
            sockets = sbdbidle.tcp_sockets(leader["pid"], proc)
            if not sockets or any(st != "0A" for _, _, st in sockets) or not sbdbidle.unix_quiet(leader["pid"], proc):
                continue  # outgoing connections may serve an active dependency
            ports = sorted({loc[1] for loc, _, _ in sockets})
            if sbrunning.DB_RE.search(c["image"] + " " + name):
                kind, reason = "database", "Review this idle database."
            keys = sbdbidle.stack_keys(name, [c])
            restart = "docker start " + name
        else:
            name = unit[3:-8]
            if keep_match(keep, name, unit) or not tcp:
                continue
            raw = sbrunning._read_owned(home, [".config", "systemd", "user", unit], uid)
            if not raw or "ExecCondition=" in raw or "treehouse:follows-main" in raw:
                continue
            meta = sbrunning.parse_unit_meta(raw)
            if not meta.get("exec") or meta.get("keep") or meta.get("importance") == "important":
                continue
            if meta.get("importance") == "safe-to-stop":
                reason = "This server is marked safe to stop."
            net = _net(members, tcp, host_ns, proc)
            ports = net["ports"]
            if not ports or not net["net_known"] or net["clients"] or net["outbound"]:
                continue
            keys = {sbagents.encode_path(k) for k in (name, meta.get("project"), meta.get("workdir")) if k}
            restart = "box serve start " + name
        if any(k and k in project for k in keys for project in projects):
            continue
        # A new process, a missed reading or a changed listener starts a fresh observation window.
        usage = _service_io(members, proc)
        if usage is None:
            continue
        ticks = {f"{p['pid']}:{p['start']}": p["cpu_all"] for p in members}
        prev = previous.get(unit) or {}
        sample = sbdbidle.SOCKET_SAMPLE if docker else "managed-all-sockets-v1"
        if prev.get("sockets") != sample:
            prev = {}
        cpu = scope_cpu(ticks, prev, now)
        # Cached reads and pipe writes can finish between checks without touching disk.
        # Compare separately: an ordinary log write can appear in both sets of counters.
        quiet = (cpu is not None and cpu < BUSY_PCT and ports == prev.get("ports") and prev.get("name") == name
                 and now - prev["ts"] <= 300
                 and all(type(prev.get(key)) is int and 0 <= value - prev[key] < SERVICE_IO_BPS * (now - prev["ts"])
                         for key, value in usage.items()))
        since = prev["since"] if quiet else now
        checks = prev["checks"] + 1 if quiet else 1
        rec = {"ticks": ticks, "ts": now, "ports": ports, "name": name, "since": since, "checks": checks}
        records[unit] = rec
        age = now - (boot + max(p["start"] for p in members) / HZ)
        rec["sockets"] = sample
        rec.update(usage)
        if docker:
            age = min(age, now - c["started"])
        if checks >= 3 and min(now - since, age) >= cfg["server_idle_h"] * 3600:
            rec["advice"] = {"kind": kind, "name": name, "reason": reason,
                             "evidence": f"No connections in {checks} checks over {int((now - since) / 60)} minutes.",
                             "usage": {"uptimeSeconds": int(age),
                                       "rssMiB": sum(max(0, p["rss"]) for p in members) // (1 << 20)},
                             "recovery": restart}
    return records


def decide_scope(f, prev, now, cfg, t3, keep=frozenset()):
    """(item or None, new state) for one agent-session scope. t3: {"running": bool, "since": epoch or 0}.
    prev: {"dead": first seen dead, "cpu": [ts, ticks], "busy": last busy ts, "client": last client ts}."""
    if f["alive"]:
        if keep_match(keep, f["unit"]):
            return None, {}
        if f["orphaned_agent"] and t3.get("running") and now - (t3.get("since") or now) >= cfg["leftover_min"] * 60:
            return _item("orphan-session", "flag", f["uid"], f["key"],
                         f"{sbagents.label(f['provider'])} session T3 no longer runs",
                         "An agent is still running, but the T3 that started it restarted since. Its chat may be "
                         "gone, so nobody can talk to it; it may still be editing files.",
                         unit=f["unit"], mem=f["rss"], pids=len(f["pids"]), procs=f["comms"],
                         fix="If you don't need it: box janitor stop ID"), {}
        return None, {}
    st = {"dead": prev.get("dead") or now, "client": prev.get("client") or now, "busy": prev.get("busy") or now}
    pct = scope_cpu(f.get("ticks") or {}, prev, now)
    if pct is None or pct >= BUSY_PCT:
        st["busy"] = now
    st["ticks"], st["ts"] = f.get("ticks") or {}, now
    if f.get("clients") or f.get("outbound") or not f.get("net_known", True):
        st["client"] = now
    if keep_match(keep, f["unit"], *f["comms"]):
        return None, st
    base = dict(unit=f["unit"], mem=f["rss"], pids=len(f["pids"]), procs=f["comms"], since=st["dead"],
                ports=f.get("ports") or [])
    who = sbagents.label(f["provider"])
    what = f"Left by a finished {who} session: " + ", ".join(f["comms"][:3])
    flag_why = None
    if f["tty"]:
        flag_why = "It has a terminal open, so a person may be using it."
    elif f["personal"]:
        flag_why = f"It runs {', '.join(f['personal'][:2])}, which a person may still use."
    elif f["database"]:
        flag_why = f"It runs a database ({', '.join(f['database'][:2])}); stopping one is your call."
    elif not f.get("net_known", True):
        flag_why = "Some of its connections can't be seen, so it may be in use."
    elif f["provider"] not in AUTO_PROVIDERS:
        flag_why = "It can't be told apart from a session whose agent is still running."
    if flag_why:
        return _item("leftover", "flag", f["uid"], f["key"], what, flag_why,
                     fix="Stop it if you don't need it: box janitor stop ID", **base), st
    if pct is not None and pct >= BUSY_PCT and prev.get("ts"):
        return _item("leftover", "flag", f["uid"], f["key"], what,
                     "Its agent session ended, but it is still using CPU, so it may be doing something useful.",
                     fix="Stop it if you don't need it: box janitor stop ID", **base), st
    # quiet: dead for the waiting time, and seen using no CPU for at least 10 minutes (a first sighting counts
    # as busy, so nothing is ever ready on the pass that first finds it)
    due = max(st["dead"] + cfg["leftover_min"] * 60, st["busy"] + 600)
    ended = f"Its agent session ended {sbrunning.ago(now - st['dead'])} ago" if now > st["dead"] else \
        "Its agent session has ended"
    if base["ports"] or f.get("outbound") or st["client"] > st["dead"]:
        due = max(due, st["client"] + cfg["server_idle_h"] * 3600)
        port = (f"It listens on port {', '.join(map(str, base['ports'][:3]))}" if base["ports"] else
                "It has connections open")
        if f.get("clients") or f.get("outbound"):
            why = f"{ended}. {port} and someone is connected right now, so its waiting time starts over."
        else:
            since = "it was first seen" if st["client"] <= st["dead"] else sbrunning.ago(now - st["client"]) + " ago"
            why = f"{ended}. {port}; nobody has connected since {since}."
        return _item("leftover-server", "auto", f["uid"], f["key"], what, why, due=due, **base), st
    return _item("leftover", "auto", f["uid"], f["key"], what, f"{ended} and it has been idle since.", due=due,
                 **base), st


def decide_zombies(z, now, cfg, uid=None):
    """An item for zombie processes under one parent, or None. They're already dead: only their parent can clear
    them. A container's first process that never collects them needs `--init`; anything else gets a nudge
    (SIGCHLD, harmless: it only reminds the parent to collect)."""
    if z["age"] < cfg["zombie_min"] * 60:
        return None
    key = f"{z['ppid']}:{z['pstart']}"
    n = z["count"]
    if not z["container"] and uid is not None and z.get("puid") != uid:
        return _item("zombies", "flag", None, key,
                     f"{n} finished process{'es' if n > 1 else ''} never collected by {z['pcomm']}",
                     "Its parent runs as another user, so only it (or a restart) can collect them.", unit=z["unit"],
                     count=n)
    if z["container"]:
        return _item("zombies", "flag", None, key,
                     f"{n} finished process{'es' if n > 1 else ''} never collected in a container ({z['pcomm']})",
                     "The container's first program doesn't collect finished processes, so they pile up until "
                     "it restarts.", unit=z["unit"], count=n,
                     fix="Start that container with --init next time (docker run --init, or init: true in compose)")
    return _item("zombies", "auto", None, key,
                 f"{n} finished process{'es' if n > 1 else ''} never collected by {z['pcomm']}",
                 "Its parent hasn't collected them. A reminder signal (harmless) usually makes it.",
                 unit=z["unit"], count=n, ppid=z["ppid"], pstart=z["pstart"], due=0)


def decide_check(c, prev, now, cfg):
    """(item or None, state) for one running check: flagged when it used no CPU at all for check_quiet_min."""
    st = {"cpu": c["cpu"], "quiet": prev.get("quiet") or now}
    if prev.get("cpu") is not None and c["cpu"] != prev["cpu"]:
        st["quiet"] = now
    if c["state"] == "T":      # held by the check queue: waiting its turn, not stuck
        st["quiet"] = now
        return None, st
    quiet = now - st["quiet"]
    if quiet < cfg["check_quiet_min"] * 60:
        return None, st
    return _item("stuck-check", "flag", None, f"{c['pid']}:{c['start']}",
                 f"{c['label']} hasn't used any CPU for {sbrunning.ago(quiet)}",
                 "It may be stuck waiting for something that never comes. The agent that started it may still be "
                 "waiting for it.", unit=c["unit"], pid=c["pid"], start=c["start"],
                 fix="Stop it if nothing is waiting for it: box janitor stop ID"), st


JOB_START_WINDOW = 3600   # a container started this long after its `docker run` began (an image pull) is still its


def decide_job(c, prev, now, cfg, alive, boot=0):
    """(item or None, state) for a test/build container (label treehouse.job=1) whose `docker run` (label
    treehouse.client=PID:START) is gone. alive(pid, start) -> bool. Only a container that `docker run` itself
    started counts: one started again later (`docker start`, a reboot) belongs to whoever did that."""
    client = c["labels"].get("treehouse.client", "")
    m = re.fullmatch(r"(\d{1,10}):(\d{1,20})", client)
    if c["labels"].get("treehouse.job") != "1" or not m:
        return None, {}
    if alive(int(m.group(1)), int(m.group(2))):
        return None, {}
    began = boot + int(m.group(2)) / HZ   # the client's start (this boot's clock)
    started = float(c.get("started") or 0)
    if not boot or not started or not began - 5 <= started <= began + JOB_START_WINDOW:
        return None, {}
    st = {"gone": prev.get("gone") or now}
    what = f"Test or build container left running: {c['name'] or c['cid'][:12]}"
    if sbrunning.DB_RE.search(c["image"] + " " + c["name"]):
        return _item("job-container", "flag", None, c["cid"], what, "The command that started it is gone, but "
                     "it runs a database.", cid=c["cid"], name=c["name"], image=c["image"], mem=c.get("mem", 0),
                     fix="Stop it if you don't need it: box janitor stop ID"), st
    return _item("job-container", "auto", None, c["cid"], what,
                 f"The command that started it ended {sbrunning.ago(now - st['gone'])} ago.",
                 cid=c["cid"], name=c["name"], image=c["image"], mem=c.get("mem", 0), since=st["gone"],
                 due=st["gone"] + cfg["job_orphan_min"] * 60), st


def decide_deleted(pid, comm, files, cfg, unit):
    """A flag for a process holding deleted files open (disk space `du` can't see), or None."""
    size = sum(b for _, b in files)
    if size < cfg["deleted_mb"] * (1 << 20):
        return None
    return _item("deleted-open", "flag", None, f"{pid}:{unit}",
                 f"{comm} holds {_gb(size)} of deleted files",
                 "Deleted files take disk space until the program that has them open stops or restarts.",
                 unit=unit, pid=pid, bytes=size, fix="Restart it when convenient")


def _gb(n):
    return f"{n / (1 << 30):.1f} GB" if n >= 1 << 30 else f"{n >> 20} MB"


# ---------- one pass over an account (census + rules) ----------

def account_pass(uid, home, procs, state, now, cfg, t3, keep, tcp=None, host_ns=None, proc="/proc",
                 containers=(), alive=None, classify=None, boot=0, deleted=False, index=None):
    """(items, new state) for one account. state: this account's part of the janitor's state."""
    items, new = [], {"scopes": {}, "checks": {}, "jobs": {}}
    known = t3.get("known") or set()
    for f in scope_facts(procs, uid, known, tcp, host_ns, proc):
        it, st = decide_scope(f, (state.get("scopes") or {}).get(f["key"]) or {}, now, cfg, t3, keep)
        if st:
            new["scopes"][f["key"]] = st
        if it:
            items.append(it)
    dead_units = {it["unit"] for it in items if it["rule"].startswith("leftover")}
    for z in zombie_facts(procs, uid, boot, now, index):
        it = decide_zombies(z, now, cfg, uid)
        if it and z["unit"] not in dead_units:
            items.append(dict(it, uid=uid))
    if classify:
        for c in check_facts(procs, uid, classify, index):
            if c["unit"] in dead_units:
                continue
            k = f"{c['pid']}:{c['start']}"
            it, st = decide_check(c, (state.get("checks") or {}).get(k) or {}, now, cfg)
            new["checks"][k] = st
            if it:
                items.append(dict(it, uid=uid))
    for c in containers:
        if keep_match(keep, c["name"]):
            continue
        it, st = decide_job(c, (state.get("jobs") or {}).get(c["cid"]) or {}, now, cfg, alive or (lambda *a: True),
                            boot)
        if st:
            new["jobs"][c["cid"]] = st
        if it:
            items.append(dict(it, uid=uid))
    if deleted:
        for p in procs.values():
            if p["uid"] != uid or p["state"] == "Z":
                continue
            _, files, _ = fd_facts(p["pid"], proc, deleted=True)
            it = decide_deleted(p["pid"], sbrunning.clean(p["comm"], 16), files, cfg, p["unit"]) if files else None
            if it:
                items.append(dict(it, uid=uid))
    return items, new


def ready(item, now):
    """True when an AUTO item's waiting time is over (it would be acted on now)."""
    return item.get("verdict") == "auto" and item.get("due") is not None and now >= item["due"]


def public_item(it, now):
    """What the account itself sees about one finding (its own report, 0640): no internal keys."""
    out = {k: it[k] for k in ("id", "rule", "verdict", "what", "why", "unit", "mem", "pids", "procs", "ports",
                              "count", "bytes", "fix", "image", "cid", "name", "pid", "start")
           if it.get(k) not in (None, "", [])}
    if it.get("rule") == "zombies":   # what `box janitor stop` signals: the parent, checked by its start time
        out.update(pid=it.get("ppid"), start=it.get("pstart"))
    if it.get("since"):
        out["age"] = int(now - it["since"])
    if it.get("verdict") == "auto" and it.get("due") is not None:
        out["in"] = max(0, int(it["due"] - now))
    return out


def summary_row(items):
    """An account's line in the machine-wide summary (readable by everyone on the machine): counts and memory
    only, never names, commands or paths."""
    row = {"auto": 0, "flag": 0, "ready": 0, "mem": 0, "rules": {}}
    now = time.time()
    for it in items:
        row[it["verdict"]] = row.get(it["verdict"], 0) + 1
        row["ready"] += 1 if ready(it, now) else 0
        row["mem"] += int(it.get("mem") or 0)
        row["rules"][it["rule"]] = row["rules"].get(it["rule"], 0) + 1
    return row
