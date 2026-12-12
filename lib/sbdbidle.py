"""Database containers stop by themselves once nobody uses them (DB_IDLE_STOP_HOURS, default 2; 0 = never).

An idle database still costs: a MongoDB Atlas Local container with no client at all used 1.4 GB of RAM, ~5% of a
core and fsynced ~16 times a second (three quarters of a machine's background disk flushes), for days. Agents start
databases for a task and never stop them (they're told not to: the user may come back). So treehouse stops them
when, for DB_IDLE_STOP_HOURS in a row:
  - nothing connected to the database from outside its own stack (a Supabase or compose stack is one unit: its
    containers talking to each other, healthchecks and loopback don't count), checked every tick (10 min), and
  - no agent of that account worked on the database's project (Claude Code transcripts, the T3 app's included, are
    kept per project folder: the stack's folder from its compose/Supabase label, else its name, e.g.
    legacy-siege-mongo -> folders with "legacy-siege"), and
  - no agent of that account is mid-turn in that project right now, and the machine isn't in hackathon mode.
Other projects' agents don't count: an account with agents busy all day elsewhere still gets its idle databases
stopped.
A stopped database keeps all its data (`docker stop`, never rm); `docker start NAME` (or `supabase start`,
`docker compose start`) brings it back. A restart policy of unless-stopped keeps it stopped across reboots.
Keep one running anyway: put its container or stack name on a line in ~/.config/treehouse/keep-running.

Root runs it from the janitor tick. It never starts a Docker daemon: rootless daemons are only asked when their
socket exists, the system daemon only when docker.service is already running (its socket would start it). On the
system Docker it only touches stacks whose compose/Supabase folder is in a treehouse account's home, judged by that
account's agents and keep list: other containers there (a home server's own apps, a plain `docker run`) are never
stopped.
"""

import json
import os
import re
import socket
import stat
import struct
import subprocess
import time

import sbcommon as sb
from sbrunning import DB_RE

STATE = os.path.join(sb.STATE_DIR, "db-idle.json")
KEEP_FILE = os.path.join(".config", "treehouse", "keep-running")
STOP_TIMEOUT = 60          # seconds a database gets to flush and shut down cleanly before Docker kills it
GROUP_LABELS = ("com.docker.compose.project", "com.supabase.cli.project")
DOCKER_BIN = ("/usr/bin/docker", "/usr/local/bin/docker")


def idle_hours(cfg):
    try:
        return max(0.0, float(str(cfg.get("DB_IDLE_STOP_HOURS", "2")).strip() or 0))
    except ValueError:
        return 2.0


# ---------- is anything connected? ----------

def _addr(h):
    ip, port = h.split(":")
    if len(ip) == 8:
        return socket.inet_ntop(socket.AF_INET, struct.pack("<I", int(ip, 16))), int(port, 16)
    raw = b"".join(struct.pack("<I", int(ip[i:i + 8], 16)) for i in range(0, 32, 8))
    a = socket.inet_ntop(socket.AF_INET6, raw)
    return (a[7:] if a.startswith("::ffff:") else a), int(port, 16)


def tcp_sockets(pid):
    """[(local (ip, port), remote (ip, port), state hex)] in the network namespace of `pid` (/proc/PID/net/tcp*
    shows that process's namespace, so a container's own view without entering it)."""
    out = []
    for f in ("tcp", "tcp6"):
        try:
            with open(f"/proc/{pid}/net/{f}") as fh:
                lines = fh.read().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            p = ln.split()
            if len(p) > 3:
                try:
                    out.append((_addr(p[1]), _addr(p[2]), p[3]))
                except (ValueError, OSError):
                    continue
    return out


def _loopback(ip):
    return ip.startswith("127.") or ip == "::1"


def outside_clients(members):
    """Connections into the stack from outside it: established, to a port the container listens on, not from
    loopback and not from another container of the same stack. None when it can't tell (a container on the
    machine's own network, or no pid): treated as in use."""
    ips = {ip for m in members for ip in m["ips"]}
    host_ns = _netns(1)
    n = 0
    for m in members:
        if not m["pid"] or m["network"] == "host" or (host_ns and _netns(m["pid"]) == host_ns):
            return None
        socks = tcp_sockets(m["pid"])
        listening = {loc[1] for loc, _, st in socks if st == "0A"}
        n += sum(1 for loc, rem, st in socks
                 if st == "01" and loc[1] in listening and not _loopback(rem[0]) and rem[0] not in ips)
    return n


def _netns(pid):
    try:
        return os.readlink(f"/proc/{pid}/ns/net")
    except OSError:
        return None


# ---------- did an agent work on it? ----------

CLAUDE_PROJECTS = os.path.join(".claude", "projects")
DB_SUFFIX_RE = re.compile(r"[-_.]?(mongo|mongodb|db|database|postgres|postgresql|pg|mysql|mariadb|redis|valkey)$")
WORKDIR_LABELS = ("com.docker.compose.project.working_dir", "com.supabase.cli.workdir")


def encode_path(path):
    """How Claude Code names a project's transcript folder: the working directory with every other character
    than letters and digits turned into '-' (/home/a/my_app -> -home-a-my-app)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def stack_keys(stack, members):
    """Strings that, found in a transcript folder's name (or an agent's working directory), tie it to this stack:
    its folder (full and last part) when compose/Supabase recorded it, and its name without a database suffix."""
    keys = set()
    for m in members:
        for lab in WORKDIR_LABELS:
            wd = (m.get("labels") or {}).get(lab)
            if wd and wd.startswith("/"):
                keys.add(encode_path(wd.rstrip("/")))
                keys.add(encode_path(os.path.basename(wd.rstrip("/"))))
    for n in {stack, *(m["name"] for m in members)}:
        keys.add(encode_path(n))
        keys.add(encode_path(DB_SUFFIX_RE.sub("", n)))
    return {k for k in keys if len(k.strip("-")) >= 4}


def _newest(d, since, depth=0):
    newest = 0.0
    try:
        it = os.scandir(d)
    except OSError:
        return 0.0
    with it:
        for e in it:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    t = _newest(e.path, since, depth + 1) if depth < 3 else 0.0
                else:
                    t = e.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if t > newest:
                newest = t
                if newest >= since:
                    return newest
    return newest


def last_agent_write(home, keys, since):
    """Newest write to the account's Claude Code transcripts (the T3 app's sessions included) in project folders
    matching `keys`, stopping early at the first one newer than `since`. 0 when none match."""
    base = os.path.join(home, CLAUDE_PROJECTS)
    newest = 0.0
    try:
        dirs = [e for e in os.scandir(base) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0.0
    for e in dirs:
        if not any(k in e.name for k in keys):
            continue
        newest = max(newest, _newest(e.path, since))
        if newest >= since:
            break
    return newest


def busy_here(uids, keys):
    """True if an agent of `uids` is mid-turn with its working directory in this stack's project."""
    for pid in sb.busy_agents(uids, seconds=3):
        try:
            cwd = encode_path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        if any(k in cwd for k in keys):
            return True
    return False


# ---------- docker ----------

def docker_bin():
    return next((p for p in DOCKER_BIN if os.access(p, os.X_OK)), None)


def _docker(exe, sock, args, timeout=60):
    try:
        r = subprocess.run([exe, "-H", f"unix://{sock}", *args], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "HOME": "/root",
                                                          "DOCKER_CLI_HINTS": "false"})
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def stacks(exe, sock):
    """{stack name: [member]} of running containers that are, or belong to a stack with, a database.
    member: {id, name, image, pid, started, network, ips}."""
    rc, out, _ = _docker(exe, sock, ["ps", "-q", "--no-trunc"])
    ids = out.split() if rc == 0 else []
    if not ids:
        return {}
    rc, out, _ = _docker(exe, sock, ["inspect", *ids])
    try:
        info = json.loads(out) if rc == 0 else []
    except ValueError:
        return {}
    groups = {}
    for c in info if isinstance(info, list) else []:
        cfg = c.get("Config") or {}
        labels = cfg.get("Labels") or {}
        name = (c.get("Name") or "").lstrip("/")
        stack = next((labels[k] for k in GROUP_LABELS if labels.get(k)), "") or name
        nets = ((c.get("NetworkSettings") or {}).get("Networks") or {})
        groups.setdefault(stack, []).append({
            "id": c.get("Id", ""), "name": name, "image": cfg.get("Image") or "", "labels": labels,
            "pid": int((c.get("State") or {}).get("Pid") or 0),
            "started": _ts((c.get("State") or {}).get("StartedAt") or ""),
            "network": (c.get("HostConfig") or {}).get("NetworkMode") or "",
            "ips": [n.get("IPAddress") for n in nets.values() if n.get("IPAddress")]
            + [n.get("GlobalIPv6Address") for n in nets.values() if n.get("GlobalIPv6Address")],
        })
    return {s: ms for s, ms in groups.items() if any(DB_RE.search(m["image"] + " " + m["name"]) for m in ms)}


def _ts(s):
    """Docker's RFC 3339 time (nanoseconds, Z) -> epoch seconds; 0 if unparseable."""
    import datetime
    try:
        base = s.split(".")[0].rstrip("Z")
        return datetime.datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def keep_list(home, uid=None):
    """Names on ~/.config/treehouse/keep-running. Root reads it, so: a regular file owned by the account (uid), never
    through a symlink, never a FIFO or device that would hang the tick, at most 64 KB."""
    path = os.path.join(home, KEEP_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return set()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid) or st.st_size > 65536:
            return set()
        data = os.read(fd, 65536).decode("utf-8", "replace")
    except OSError:
        return set()
    finally:
        os.close(fd)
    return {ln.strip() for ln in data.splitlines() if ln.strip() and not ln.startswith("#")}


def own_socket(path, uid):
    """An account's rootless Docker socket, only if it really is that: a socket (not a symlink to another daemon's)
    owned by the account."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == uid


def stack_owner(members, accts):
    """The account whose home holds the stack's compose/Supabase folder, or None. On the system Docker only these
    stacks are treehouse's to stop: anything else there (a home server's own apps, a plain `docker run`) is left
    alone, since nothing says who started it."""
    for m in members:
        for lab in WORKDIR_LABELS:
            wd = (m.get("labels") or {}).get(lab) or ""
            if not wd.startswith("/"):
                continue
            wd = os.path.realpath(wd)
            for pw in accts.values():
                home = os.path.realpath(pw.pw_dir)
                if home not in ("/", "") and (wd == home or wd.startswith(home + "/")):
                    return pw
    return None


# ---------- the decision (pure: tested in tests/test_db_idle.py) ----------

def decide(prev, stack, members, clients, agent_at, now, hours, keep=frozenset()):
    """(new state for this stack, stop?) for one stack.
    prev: {"used": ts} from the last tick or {}. clients: outside connections now (None = can't tell).
    agent_at: the account's newest agent transcript write."""
    started = max((m["started"] for m in members), default=0)
    used = max(prev.get("used") or now, started)  # first sighting, or (re)started since: a full quiet period first
    if clients is None or clients > 0:
        used = now
    used = max(used, agent_at)
    stop = (hours > 0 and now - used >= hours * 3600 and stack not in keep
            and not any(m["name"] in keep for m in members))
    return {"used": used}, stop


# ---------- the pass ----------

def accounts(cfg, users):
    names = set(users) | set(sb.admin_users(cfg))
    own = sb.owner_account(cfg)
    if own:
        names.add(own.pw_name)
    import pwd
    out = {}
    for n in sorted(names):
        try:
            out[n] = pwd.getpwnam(n)
        except KeyError:
            continue
    return out


def system_docker_running():
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", "docker.service"], timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run(cfg, users, now=None, dry=False):
    """One tick. Returns [(account, stack, action)] for the log."""
    hours = idle_hours(cfg)
    exe = docker_bin()
    if hours <= 0 or not exe or str(cfg.get("HACKATHON", "")) == "1":
        return []
    now = now or time.time()
    since = now - hours * 3600
    accts = accounts(cfg, users)
    daemons = []  # (account or "" for the system daemon, socket, the account's passwd entry or None)
    for name, pw in accts.items():
        sock = f"/run/user/{pw.pw_uid}/docker.sock"
        if own_socket(sock, pw.pw_uid):
            daemons.append((name, sock, pw))
    if os.path.exists("/var/run/docker.sock") and system_docker_running():
        daemons.append(("", "/var/run/docker.sock", None))
    state = sb.read_json(STATE, {}) or {}
    seen, actions = {}, []
    for acct, sock, pw0 in daemons:
        found = stacks(exe, sock)
        if not found:
            continue
        for stack, members in sorted(found.items()):
            pw = pw0 or stack_owner(members, accts)
            if pw is None:
                continue
            uids, keep = {pw.pw_uid}, keep_list(pw.pw_dir, pw.pw_uid)
            key = f"{acct or 'system'}/{stack}"
            keys = stack_keys(stack, members)
            agent_at = last_agent_write(pw.pw_dir, keys, since)
            rec, stop = decide(state.get(key) or {}, stack, members, outside_clients(members), agent_at, now,
                               hours, keep)
            seen[key] = rec
            if not stop or busy_here(uids, keys):  # never under an agent mid-turn in that project
                continue
            if dry:
                actions.append((acct, stack, "would stop"))
                continue
            rc, _, err = _docker(exe, sock, ["stop", "-t", str(STOP_TIMEOUT), *[m["id"] for m in members]],
                                 timeout=STOP_TIMEOUT * len(members) + 60)
            idle_h = round((now - rec["used"]) / 3600, 1)
            if rc == 0:
                seen.pop(key, None)
                sb.log_event("db_idle_stopped", pw.pw_name, stack=stack, idle_h=idle_h,
                             containers=len(members))
                actions.append((acct, stack, f"stopped after {idle_h:g} h unused"))
            else:
                actions.append((acct, stack, f"stop failed: {err.strip()[-200:]}"))
    if not dry:
        sb.write_json(STATE, seen, mode=0o644)
    return actions
