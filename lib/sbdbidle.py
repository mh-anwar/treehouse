"""Database containers stop by themselves once nobody uses them (DB_IDLE_STOP_HOURS, default 2; 0 = never).

An idle database still costs: a MongoDB Atlas Local container with no client at all used 1.4 GB of RAM, ~5% of a
core and fsynced ~16 times a second (three quarters of a machine's background disk flushes), for days. Agents start
databases for a task and never stop them (they're told not to: the user may come back). So treehouse stops them
when, for DB_IDLE_STOP_HOURS in a row:
  - no outside client connected to the stack, no worker connected outside the stack,
    and no named Unix socket showed possible use, checked every tick (10 min).
  - no docker exec command was in progress in any member (an import or backup may use only internal connections),
  - no agent of that account worked on the database's project: Claude Code transcripts (the T3 app's included) are
    kept per project folder: the stack's folder from its compose/Supabase label, else its name, e.g.
    shop-api-mongo -> folders with "shop-api"; Codex sessions and Gemini's project folders the same way; any other
    agent (Antigravity, OpenCode, ...) counts while its session runs in that project (lib/sbagents.py), and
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
import math
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import time

import sbagents
import sbcommon as sb
import sbrunning
from sbrunning import DB_RE

STATE = os.path.join(sb.STATE_DIR, "db-idle.json")
KEEP_FILE = os.path.join(".config", "treehouse", "keep-running")
STOP_TIMEOUT = 60          # seconds a database gets to flush and shut down cleanly before Docker kills it
GROUP_LABELS = ("com.docker.compose.project", "com.supabase.cli.project")


def idle_hours(cfg):
    try:
        hours = float(str(cfg.get("DB_IDLE_STOP_HOURS", "2")).strip() or 0)
        return hours if math.isfinite(hours) and hours > 0 else 0.0
    except ValueError:
        return 0.0


# ---------- is anything connected? ----------

def _addr(h):
    ip, port = h.split(":")
    if len(ip) == 8:
        return socket.inet_ntop(socket.AF_INET, struct.pack("<I", int(ip, 16))), int(port, 16)
    raw = b"".join(struct.pack("<I", int(ip[i:i + 8], 16)) for i in range(0, 32, 8))
    a = socket.inet_ntop(socket.AF_INET6, raw)
    return (a[7:] if a.startswith("::ffff:") else a), int(port, 16)


def tcp_sockets(pid, proc="/proc"):
    """Sockets in the container's network namespace, or None for a partial or unreadable sample."""
    out = []
    for family in ("tcp", "tcp6"):
        try:
            with open(f"{proc}/{pid}/net/{family}") as fh:
                if "local_address" not in fh.readline():
                    return None
                for line in fh:
                    p = line.split()
                    if len(p) < 4 or not re.fullmatch(r"[0-9A-F]{2}", p[3]):
                        return None
                    out.append((_addr(p[1]), _addr(p[2]), p[3]))
                    if len(out) > 32768:
                        return None
        except (OSError, ValueError, struct.error):
            return None
    return out


SOCKET_SAMPLE = 3  # Earlier observations missed outbound-only workers. Require a new quiet window.
_UNIX_ROW = re.compile(rb"[0-9a-fA-F]+: +[0-9a-fA-F]{8} +[0-9a-fA-F]{8} +([0-9a-fA-F]{8}) +"
                       rb"([0-9a-fA-F]{4}) +([0-9a-fA-F]{2}) +[0-9]+(?: (.+))?\n")


def _private_unix_listener(root, path):
    """A client from another network namespace may not appear in this socket table.
    Require the listener itself to be on the container's root mount. Never follow a
    container-supplied path into the host or open a device, FIFO or socket for I/O."""
    import ctypes
    if (not path.startswith(b"/") or b"\0" in path or sys.platform != "linux"
            or os.uname().machine not in ("x86_64", "aarch64") or ctypes.sizeof(ctypes.c_void_p) != 8):
        return False
    # Linux openat2(2), asm/unistd_64.h and asm-generic/unistd.h. O_PATH only inspects metadata.
    # Resolve absolute symlinks inside root and refuse magic links or any mount crossing, including binds.
    resolve_in_root, no_magiclinks, no_xdev = 0x10, 0x02, 0x01
    how = (ctypes.c_uint64 * 3)(os.O_PATH | os.O_CLOEXEC, 0, resolve_in_root | no_magiclinks | no_xdev)
    parent = os.open(root, os.O_PATH | os.O_DIRECTORY)
    try:
        fd = ctypes.CDLL(None).syscall(437, parent, path, ctypes.byref(how), ctypes.sizeof(how))
    finally:
        os.close(parent)
    if fd < 0:  # unavailable syscall, shared socket path or missing evidence
        return False
    try:
        return stat.S_ISSOCK(os.fstat(fd).st_mode)
    finally:
        os.close(fd)


def unix_quiet(pid, proc="/proc"):
    """Only unnamed internal endpoints and private passive stream listeners are clear."""
    try:
        with open(f"{proc}/{pid}/net/unix", "rb") as f:
            header = f.readline(512)
            if not header.endswith(b"\n") or header.split() != b"Num RefCount Protocol Flags Type St Inode Path".split():
                return False
            listeners = 0
            for i, line in enumerate(f):
                match = _UNIX_ROW.fullmatch(line)
                if not match or i >= 32768:
                    return False
                flags, kind, state, name = match.groups()
                if not name:
                    continue
                listeners += 1
                if (flags != b"00010000" or kind not in (b"0001", b"0005") or state != b"01" or listeners > 128
                        or not _private_unix_listener(f"{proc}/{pid}/root", name)):
                    return False
    except OSError:
        return False
    return True


def _loopback(ip):
    return ip.startswith("127.") or ip == "::1"


def outside_clients(members):
    """Count outside database clients and workers connected beyond their own stack.
    Treat named Unix clients and unavailable evidence as unknown, keeping the stack running."""
    # An exec can use just loopback or a stack-local connection. Skip the socket
    # walks when the existing inspect sample already rules out a quiet stack.
    if any(m.get("exec_quiet") is not True for m in members):
        return None
    ips = {ip for member in members for ip in member["ips"]}
    host_ns = _netns(1)
    n = 0
    for m in members:
        ns = _netns(m["pid"]) if m["pid"] else None
        if not host_ns or not ns or ns == host_ns or m["network"] in ("", "host", "none"):
            return None
        socks = tcp_sockets(m["pid"])
        if socks is None or not unix_quiet(m["pid"]):
            return None
        listening = {loc[1] for loc, _, st in socks if st == "0A"}
        database = DB_RE.search(m["image"] + " " + m["name"])
        if not listening and database:
            return None
        # Docker stops the entire stack. A worker may only poll an external queue,
        # whereas an idle database can make its own background telemetry requests.
        n += sum(1 for loc, rem, st in socks
                 if st != "0A" and (not database or loc[1] in listening)
                 and not _loopback(rem[0]) and rem[0] not in ips)
    return n


def _netns(pid):
    try:
        return os.readlink(f"/proc/{pid}/ns/net")
    except OSError:
        return None


# ---------- did an agent work on it? ----------

DB_SUFFIX_RE = re.compile(r"[-_.]?(mongo|mongodb|db|database|postgres|postgresql|pg|mysql|mariadb|redis|valkey)$")
WORKDIR_LABELS = ("com.docker.compose.project.working_dir", "com.supabase.cli.workdir")


encode_path = sbagents.encode_path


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


def stack_workdirs(members):
    """The stack's project folders, as compose/Supabase recorded them."""
    return sorted({(m.get("labels") or {}).get(lab).rstrip("/") for m in members for lab in WORKDIR_LABELS
                   if str((m.get("labels") or {}).get(lab) or "").startswith("/")})


def last_agent_write(home, keys, since, now=None, uid=None, workdirs=(), codex_cache=None):
    """Newest sign that an agent of the account worked on a project matching `keys` (lib/sbagents.py: Claude
    transcripts, the T3 app's included, Codex sessions, Gemini's project folders, and now while another agent's
    session runs there), stopping early at the first one newer than `since`. 0 when none match."""
    return sbagents.last_project_activity(home, keys, since, now or time.time(), uid, workdirs, codex_cache=codex_cache)


def busy_here(pw, keys, cache):
    """Sample once per owner with a stop candidate. An active server can need the DB between requests."""
    uid = pw.pw_uid
    if uid not in cache:
        servers = [it for it in sbrunning.running(uid) if it.get("stop") == "server"]
        paths = []
        for server in servers:
            meta = sbrunning.server_meta(pw.pw_dir, server["name"], uid)
            paths.extend(encode_path(s) for s in (server["name"], meta.get("project"), meta.get("workdir")) if s)
        cache[uid] = (paths, sb.busy_agents({uid}, seconds=3))
    projects, agents = cache[uid]
    if any(k in project for k in keys for project in projects):
        return True
    for pid in agents:
        try:
            cwd = encode_path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        if any(k in cwd for k in keys):
            return True
    return False


# ---------- docker ----------

def docker_bin():
    return sb.real_docker()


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
    None when Docker couldn't be asked (that isn't "none")."""
    rc, out, err = _docker(exe, sock, ["ps", "-q", "--no-trunc"])
    if rc != 0:
        print(f"databases: {exe} at {sock} failed ({rc}): {err.strip()[-200:]}", file=sys.stderr)
        return None
    ids = out.split()
    if not ids:
        return {}
    rc, out, err = _docker(exe, sock, ["inspect", *ids])
    try:
        info = json.loads(out) if rc == 0 else None
    except ValueError:
        info = None
    if (not isinstance(info, list) or len(info) != len(ids)
            or {str(c.get("Id")) for c in info if isinstance(c, dict)} != set(ids)):
        why = err.strip()[-200:] if rc else "incomplete or invalid container list"
        print(f"databases: {exe} inspect at {sock} failed ({rc}): {why}", file=sys.stderr)
        return None
    groups = {}
    for c in info:
        cfg = c.get("Config") or {}
        labels = cfg.get("Labels") or {}
        name = (c.get("Name") or "").lstrip("/")
        stack = next((labels[k] for k in GROUP_LABELS if labels.get(k)), "") or name
        nets = ((c.get("NetworkSettings") or {}).get("Networks") or {})
        groups.setdefault(stack, []).append({
            "id": c.get("Id", ""), "name": name, "image": cfg.get("Image") or "", "labels": labels,
            "pid": int((c.get("State") or {}).get("Pid") or 0),
            "started": _ts((c.get("State") or {}).get("StartedAt") or ""),
            "protected": protected_container(c.get("HostConfig") or {}, labels),
            # Docker returns null or [] when idle. Retain no command IDs or arguments.
            "exec_quiet": "ExecIDs" in c and c["ExecIDs"] in (None, []),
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


def protected_container(host, labels):
    """Never stop an automatically removed container or one marked as persistent."""
    return (host.get("AutoRemove") is not False or not isinstance(host.get("RestartPolicy"), dict) or
            (host.get("RestartPolicy") or {}).get("Name") not in ("", "no", "on-failure", "unless-stopped") or
            str(labels.get("treehouse.importance", "")).lower() == "important" or
            str(labels.get("treehouse.keep-running", "")).lower() not in ("", "false", "0", "no"))


def keep_list(home, uid=None, strict=False):
    """Names on ~/.config/treehouse/keep-running. Root reads it, so: a regular file owned by the account (uid), never
    through a symlink, never a FIFO or device that would hang the tick, at most 64 KB."""
    path = os.path.join(home, KEEP_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return set()
    except OSError:
        return None if strict else set()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid) or st.st_size > 65536:
            return None if strict else set()
        data = os.read(fd, 65536).decode("utf-8", "replace")
    except OSError:
        return None if strict else set()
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
    owners = set()
    for wd in stack_workdirs(members):
        folder = os.path.realpath(wd)
        matches = [pw.pw_name for pw in accts.values() if (home := os.path.realpath(pw.pw_dir)) not in ("/", "")
                   and (folder == home or folder.startswith(home + "/"))]
        if len(matches) != 1:
            return None
        owners.add(matches[0])
    return accts.get(next(iter(owners))) if len(owners) == 1 else None


# ---------- the decision (pure: tested in tests/test_db_idle.py) ----------

def decide(prev, stack, members, clients, agent_at, now, hours, keep=frozenset()):
    """A ten-minute tick must see the same running stack throughout a continuous quiet period.
    Start over after a partial reading or an older record that only checked sockets."""
    generation = sorted([m["id"], m["started"], m["pid"]] for m in members)
    previous = prev.get("sample")
    continuous = (prev.get("sockets_and_exec") == SOCKET_SAMPLE and prev.get("generation") == generation
                  and isinstance(previous, (int, float))
                  and 0 < now - previous <= 15 * 60 and 0 < prev.get("used", 0) <= previous)
    used = prev["used"] if continuous else now
    if (not members or keep is None or stack in keep or clients != 0 or hours <= 0 or
            any(m["name"] in keep or m.get("protected") or not 0 < m["started"] <= now for m in members)):
        used = now
    used = max(used, agent_at, *(m["started"] for m in members))
    sample = SOCKET_SAMPLE if clients is not None else None
    return {"used": used, "sample": now, "generation": generation, "sockets_and_exec": sample}, bool(
        continuous and hours > 0 and now - used >= hours * 3600)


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
        if not dry and sb.read_json(STATE, {}):
            sb.write_json(STATE, {}, mode=0o600)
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
    seen, actions, activity = {}, [], {}
    codex_cache = {}
    for acct, sock, pw0 in daemons:
        found = stacks(exe, sock)
        # A failed check is not evidence of idleness. Drop that daemon's timers so the
        # next successful sighting starts a full quiet period, even after a long outage.
        if not found:
            continue
        for stack, members in sorted(found.items()):
            pw = pw0 or stack_owner(members, accts)
            if pw is None:
                continue
            keep = keep_list(pw.pw_dir, pw.pw_uid, strict=True)
            key = f"{acct or 'system'}/{stack}"
            keys = stack_keys(stack, members)
            clients = outside_clients(members)
            # Active or uncertain stacks already restart the timer. Avoid walking project histories there.
            agent_at = 0
            if clients == 0:
                agent_at = last_agent_write(pw.pw_dir, keys, since, now, pw.pw_uid, stack_workdirs(members),
                                            codex_cache)
            rec, stop = decide(state.get(key) or {}, stack, members, clients, agent_at, now, hours, keep)
            seen[key] = rec
            if not stop:
                continue
            # Between sampling agent activity and stopping, a container can restart under the same
            # ID, another service can join the stack, or the owner can add it to the keep list.
            if busy_here(pw, keys, activity):
                rec["used"] = now
                continue
            fresh = (stacks(exe, sock) or {}).get(stack)
            if (not fresh or fresh != members or outside_clients(fresh) != 0 or
                    keep_list(pw.pw_dir, pw.pw_uid, strict=True) != keep):
                seen.pop(key, None)  # a changed or partial final observation cannot start a quiet window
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
        sb.write_json(STATE, seen, mode=0o600)
    return actions
