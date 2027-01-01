"""Sample the janitor's existing process list. No subprocesses, logs, command lines on disk or stop actions."""

import os
import re
from pathlib import Path

import sbagents
import sbcommon as sb
import sbproblems
import sbrunning
import sbsweep

WINDOW = 36 * 60
MAX_GAP = 5 * 60
ESCALATE = 30 * 60
SERVICE = re.compile(r"sb-([a-zA-Z0-9][a-zA-Z0-9_-]{0,39})\.service")
CHATS = ("sb-t3.service", "sb-dream-code.service", "t3code.service")


def counters(accts, root="/sys/fs/cgroup"):
    """Cumulative account writes (includes rootless containers) and full chat IO waits in microseconds."""
    writes, waits = {}, {}
    for uid in accts:
        base = Path(root) / "user.slice" / f"user-{uid}.slice"
        size = written(base)
        if size is not None:
            writes[str(uid)] = size
        for unit in CHATS:
            try:
                data = (base / f"user@{uid}.service" / "app.slice" / unit / "io.pressure").read_text()
            except OSError:
                continue
            total = re.search(r"^full .*\btotal=(\d+)", data, re.M)
            if total:
                waits[f"{uid}/{unit}"] = int(total[1])
    return writes, waits


def cwd(pid):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def mounted_under(argv, base):
    """Only accept a bind source in the same service tree, never a shell command or prefix match."""
    for i, arg in enumerate(argv):
        if arg in ("-v", "--volume", "--mount") and i + 1 < len(argv):
            arg = argv[i + 1]
        elif arg.startswith(("--volume=", "--mount=")):
            arg = arg.split("=", 1)[1]
        else:
            continue
        for field in arg.split(","):
            path = field.removeprefix("source=").removeprefix("src=").split(":", 1)[0]
            if os.path.normpath(path).startswith(base + "/"):
                return True
    return False


def origin(uid, home, client, procs, services, read_cwd):
    """Follow the janitor's existing treehouse.client label through the wrapper and shell to the agent."""
    m = re.fullmatch(r"(\d{1,10}):(\d{1,20})", client)
    p = procs.get(int(m[1])) if m else None
    if not p or p["start"] != int(m[2]):
        return ""
    argv = p["argv"]
    for _ in range(16):
        if not p or p["uid"] != uid or p.get("puid", uid) != uid:
            return ""
        if sbagents.which(p["comm"], p["argv"]):
            if SERVICE.fullmatch(p["unit"]) and p["unit"] not in CHATS:
                return p["unit"]
            folder = read_cwd(p["pid"])
            if not folder.startswith(home + "/"):
                return ""
            rel = folder[len(home) + 1:]
            # Match a live, named service rooted at exactly ~/services/NAME. Shared project
            # directories and prefix matches alone are insufficient evidence for a pause.
            parts = rel.split("/")
            if len(parts) >= 2 and parts[0] == "services":
                unit = services.get((uid, parts[1]))
                base = os.path.join(home, "services", parts[1])
                if unit and mounted_under(argv, base):
                    return unit
            if len(rel) <= 160 and all(re.fullmatch(r"[\w.-]+", x) and x not in (".", "..") for x in parts):
                return "~/" + rel
            return ""
        p = procs.get(p["ppid"])
    return ""


def written(path):
    try:
        data = (path / "io.stat").read_text()
        return sum(map(int, re.findall(r"\bwbytes=(\d+)", data)))
    except OSError:
        return None


def job_snapshot(accts, procs, clients, root="/sys/fs/cgroup", read_cwd=cwd):
    """Only kernel counters and cwd links. Use already collected container labels, never open project files."""
    scopes, services = set(), {}
    for p in procs.values():
        uid, unit = p["uid"], p["unit"]
        if uid not in accts:
            continue
        docker = sbsweep.DOCKER_SCOPE_RE.fullmatch(unit)
        if docker and p["cg"].endswith(f"/heavy.slice/{unit}"):
            scopes.add((uid, docker[1]))
        service = SERVICE.fullmatch(unit)
        if service and unit not in CHATS and procs.get(p["ppid"], {}).get("unit") != unit:
            if read_cwd(p["pid"]) == os.path.join(accts[uid].pw_dir, "services", service[1]):
                services[uid, service[1]] = unit
    jobs = {}
    bases = {}
    for uid in accts:
        base = Path(root) / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / "heavy.slice"
        bases[uid] = base
        jobs[str(uid)] = {"total": written(base) if len(scopes) <= 256 else None, "scopes": {}}
    for uid, cid in sorted(scopes)[:256]:
        base = bases[uid]
        source = origin(uid, accts[uid].pw_dir, clients.get((uid, cid), ""), procs, services, read_cwd)
        jobs[str(uid)]["scopes"][cid] = [source, written(base / f"docker-{cid}.scope")]
    return jobs


def job_deltas(before, after):
    """Charge individual scopes when projects overlap. Only use the surviving parent delta for a single origin."""
    out = {}
    for uid, sample in after.items():
        previous = before.get(uid)
        if not previous:
            continue
        old, new = previous["scopes"], sample["scopes"]
        sources = {v[0] for v in (*old.values(), *new.values())}
        for cid, (source, size) in new.items():
            if not source or size is None:
                continue
            data = out.setdefault(f"{uid}/jobs/{source}", [0, 0])
            last = old.get(cid, [source, 0])[1]
            data[0] += cid not in old
            if last is not None:
                data[1] += max(0, size - last)
        # A finished scope takes its last bytes with it. Never add the parent on top of child writes.
        if len(sources) == 1 and previous["total"] is not None and sample["total"] is not None:
            source = next(iter(sources))
            if source and old.keys() - new.keys():
                data = out.setdefault(f"{uid}/jobs/{source}", [0, 0])
                data[1] = max(data[1], sample["total"] - previous["total"])
    return out


def measure(prev, procs, writes, waits, now, jobs=None):
    """Count launches in distinct intervals so one parallel burst or one long build cannot qualify."""
    elapsed = now - prev.get("ts", 0)
    if not 0 < elapsed <= MAX_GAP:
        prev = {}
    current = {}
    for p in procs.values():
        unit = p["unit"]
        if unit in CHATS or not SERVICE.fullmatch(unit) or str(p["uid"]) not in writes:
            continue
        if sbagents.which(p["comm"], p["argv"]):
            current.setdefault(f'{p["uid"]}/{unit}', []).append([p["pid"], p["start"]])
    old = prev.get("agents", {})
    deltas = job_deltas(prev.get("jobs", {}), jobs or {})
    for cause in set(current) | set(old):
        uid = cause.split("/")[0]
        before = prev.get("writes", {}).get(uid)
        if before is not None and writes.get(uid, -1) >= before:
            fresh = set(map(tuple, current.get(cause, []))) - set(map(tuple, old.get(cause, [])))
            deltas[cause] = [int(bool(fresh)), writes[uid] - before]
    rows = {}
    for cause in sorted(set(deltas) | set(prev.get("rows", {})))[:256]:
        uid = cause.split("/")[0]
        history = [r for r in prev.get("rows", {}).get(cause, []) if now - r[0] < WINDOW]
        wait = max((v - prev["waits"].get(k, v) for k, v in waits.items()
                    if k.split("/")[0] != uid), default=0)
        if cause in deltas:
            count, size = deltas[cause]
            history.append([now, count, size, wait >= elapsed * 10_000, elapsed])
        if history:
            rows[cause] = history[-40:]
    active = {}
    for cause, history in rows.items():
        launches = [r[0] for r in history if r[1]]
        size = sum(r[2] for r in history)
        if (len(launches) < 6 or launches[-1] - launches[0] < 20 * 60 or now - launches[-1] > 8 * 60
                or size < 15_000_000_000 or sum(r[2] >= 500_000_000 for r in history) < 6):
            continue
        since = prev.get("active", {}).get(cause, {}).get("since", now)
        stalls = [r[0] for r in history if r[2] >= 500_000_000 and r[0] >= since and r[3]]
        escalate = now - since >= ESCALATE and len(stalls) >= 3 and now - stalls[-1] <= 8 * 60
        active[cause] = dict(since=since, count=sum(r[1] for r in history), size=size, seconds=now - history[0][0] + history[0][4],
                             stalls=len(stalls), escalate=escalate)
    return dict(ts=now, jobs=jobs or {}, agents=current, writes=writes, waits=waits, rows=rows, active=active)


def report_path(name):
    return os.path.join(sb.USER_STATE, name, "stewards.json")


def pause_candidate(pw, name, members, tcp, host_ns):
    """A suggestion only. Reject unknowns, databases and services that may have clients."""
    if not members or len(members) > 32 or not host_ns or any(
            sbrunning.DB_RE.search(p["comm"]) or p["tty"] for p in members):
        return False
    meta = sbrunning.server_meta(pw.pw_dir, name, pw.pw_uid)
    if (meta.get("importance") != "safe-to-stop" or meta.get("keep") or meta.get("port")
            or meta.get("url") or sbrunning.DB_RE.search(name)):
        return False
    net = sbsweep._net(members, tcp, host_ns, "/proc")
    return net["net_known"] and not net["ports"] and not net["clients"] and not net["outbound"]


def publish(accts, owner, state, procs, tcp, host_ns):
    reports = {uid: [] for uid in accts}
    groups = {}
    if owner:
        for p in procs.values():
            cause = f'{p["uid"]}/{p["unit"]}'
            if SERVICE.fullmatch(p["unit"]) and p["unit"] not in CHATS:
                groups.setdefault(cause, []).append(p)
    for cause, facts in state["active"].items():
        uid, source = cause.split("/", 1)
        uid = int(uid)
        if uid not in accts:
            continue
        pw = accts[uid]
        docker = source.startswith("jobs/")
        unit = source.removeprefix("jobs/")
        service = SERVICE.fullmatch(unit)
        name = service[1] if service else ""
        key = sbproblems.key_of("steward", pw.pw_name, unit)
        who = f"box serve {name}" if name else f"jobs started by agents in {unit}"
        event = "new Docker jobs" if docker else "samples with new agents"
        scope = "Docker scopes and shared heavy slice" if docker else "account"
        line = (f'{pw.pw_name}, {who}: {facts["count"]} {event} over {facts["seconds"] // 60} minutes. '
                f'Writes ({scope}): {facts["size"]/1e9:.1f} GB (can include other work). '
                f'Other accounts had chat disk waits in {facts["stalls"]} heavy samples since detection '
                'in this window. Verify the trigger and actual writer.')
        reports[uid].append(dict(key=key, evidence=line, proposal=False))
        if facts["escalate"] and owner and owner.pw_uid in reports and uid != owner.pw_uid:
            eligible = name and pause_candidate(pw, name, groups.get(f"{uid}/{unit}"), tcp, host_ns)
            plan = f"Draft to {pw.pw_name}: Your {name or unit} checks keep running while chats wait for disk. "
            if eligible:
                plan += (f"Can you pause it once idle with box serve stop {name}, then resume with "
                         f"box serve start {name} after limiting checks to the latest version?")
            else:
                plan += "Could you limit checks to the latest version, one at a time? No safe pause identified."
            reports[owner.pw_uid].append(dict(key=key, evidence=line + " " + plan, proposal=True))
    for uid, items in reports.items():
        path = report_path(accts[uid].pw_name)
        if items or os.path.exists(path):
            if not items and not sb.read_json(path, {}).get("items"):
                continue
            os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
            sb.write_json(path, dict(ts=state["ts"], items=items), mode=0o640, owner=(0, accts[uid].pw_gid))
