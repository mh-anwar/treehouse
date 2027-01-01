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
        try:
            data = (base / "io.stat").read_text()
            writes[str(uid)] = sum(map(int, re.findall(r"\bwbytes=(\d+)", data)))
        except OSError:
            continue
        for unit in CHATS:
            try:
                data = (base / f"user@{uid}.service" / "app.slice" / unit / "io.pressure").read_text()
            except OSError:
                continue
            total = re.search(r"^full .*\btotal=(\d+)", data, re.M)
            if total:
                waits[f"{uid}/{unit}"] = int(total[1])
    return writes, waits


def measure(prev, procs, writes, waits, now):
    """Count intervals with new agents, so one parallel launch or one long build can't qualify."""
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
    rows = {}
    for cause in sorted(set(current) | set(prev.get("rows", {})))[:256]:
        uid = cause.split("/")[0]
        before = prev.get("writes", {}).get(uid)
        if before is None or writes.get(uid, -1) < before:
            continue
        history = [r for r in prev["rows"].get(cause, []) if now - r[0] < WINDOW]
        fresh = set(map(tuple, current.get(cause, []))) - set(map(tuple, old.get(cause, [])))
        wait = max((v - prev["waits"].get(k, v) for k, v in waits.items()
                    if k.split("/")[0] != uid), default=0)
        written = writes[uid] - before
        # Don't charge writes to a service missing from both ends of the sample.
        if cause in current or cause in old:
            history.append([now, bool(fresh), written, wait >= elapsed * 10_000, elapsed])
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
        active[cause] = dict(since=since, intervals=len(launches), size=size, seconds=now - history[0][0] + history[0][4],
                             stalls=len(stalls), escalate=escalate)
    return dict(ts=now, agents=current, writes=writes, waits=waits, rows=rows, active=active)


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
            if state["active"].get(cause, {}).get("escalate"):
                groups.setdefault(cause, []).append(p)
    for cause, facts in state["active"].items():
        uid, unit = cause.split("/")
        uid = int(uid)
        pw = accts[uid]
        name = SERVICE.fullmatch(unit)[1]
        key = sbproblems.key_of("steward", pw.pw_name, unit)
        line = (f'{pw.pw_name}, box serve {name}: new agent processes in {facts["intervals"]} samples '
                f'over {facts["seconds"] // 60} minutes. Account writes during activity: {facts["size"]/1e9:.1f} GB '
                f'(includes other work). Other accounts had chat disk waits in {facts["stalls"]} heavy samples '
                'in this window since detection. Correlation only. Verify the trigger and actual writer.')
        reports[uid].append(dict(key=key, evidence=line, proposal=False))
        if facts["escalate"] and owner and owner.pw_uid in reports and uid != owner.pw_uid:
            eligible = pause_candidate(pw, name, groups.get(cause), tcp, host_ns)
            plan = f"Draft to {pw.pw_name}: Your {name} automation keeps starting agents while chats wait for disk. "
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
