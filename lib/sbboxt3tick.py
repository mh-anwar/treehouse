"""T3 Code's upkeep every 10 minutes: restarts onto the machine's version, sleep, the owner T3's move."""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse

import sbcommon as sb
import sbcrash
import sbhealmerge
import sbt3guard
from sbboxcore import BRAND, CFG, HOME, ME, T3_PROXY, T3_UNIT, fed_peers, is_friend, sctl, user_env
from sbboxt3 import (
    T3_AGENTS_SLICE, T3_AGENTS_WEIGHT, T3_BACKUP, T3_MANAGED_MARK, T3_OLD, T3_OLD_DROPIN, T3_OWNER_JSON,
    T3_RETIRED_MARK, T3_SOCKET, T3_TICK_STATE, is_t3_owner, listening, owner_t3_fresh, owner_t3_ports, t3_db_state,
    t3_ensure, t3_env, t3_live_env, t3_old_installed, t3_ports, t3_revive, t3_running_version, t3_runtime_info, t3_up,
    t3_write_units)
from sbboxagents import tools
from sbboxskills import (
    skills_repo_conf, skills_repo_guess, skills_repo_hook_ensure, skills_repo_nudge, skills_repo_paths,
    skills_repo_set, skills_repo_sync)
from sbboxaccounts import account_tick
from sbboxfed import t3_id_renew_pending
from sbboxcrash import crash_tick, machine_trouble
from sbboxproblems import problems_tick, steward_tick

# The janitor's tick (every 10 min, root) runs `box _t3-tick` as every account with a T3. Root only reads and decides
# what it passes in (the target version, the hackathon flag, whether this account's agents used CPU in its own
# sample); this side reads T3's database read-only and its own process tree, then at most:
#   - restarts T3 (sb-t3.service; the socket stays, so a client reconnects by itself) onto the box's version, once
#     nothing has run in it for T3_RESTART_QUIET_MIN;
#   - puts it to sleep (stops sb-t3 + its proxy, the socket stays and the next visit wakes it in a few seconds)
#     after T3_IDLE_STOP_HOURS with no client and no work, never during hackathon mode or with scheduled tasks on;
#   - wakes a sleeping T3 that has scheduled tasks (T3 skips a fixed-time run it was down for);
#   - the owner only, once: moves their T3 from T3's own t3code.service (which T3 and its desktop app update to
#     any channel, from a launcher path pinned at install time) to sb-t3 like everyone's, when idle; if the new one
#     doesn't answer, t3code.service comes back (with the database copy, if anything migrated it).
# "Work" is judged by "not finished" in T3's tables (unknown is never idle) plus processes: agents using CPU,
# commands an agent started (background jobs, watchers), programs in T3's terminals.

T3_DONE = ("completed", "failed", "cancelled", "interrupted", "rolled_back", "resolved", "expired")
T3_STALE = 86400  # a row still "running" after a day without an update is a leftover from a crash
T3_MOVE_RETRY = 86400  # a failed move of the owner T3 is tried again after this long (or for a new version)


def iso_ts(v):
    """'2026-11-28T06:17:37.784Z' -> epoch (UTC), else 0."""
    import calendar
    try:
        return calendar.timegm(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0


def t3_db_path():
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "statev2.sqlite")


def _live_t3_work(con, old):
    """Positive proof only. Match T3's small partial indexes, including the IN-list order.
    A missing index or unknown state always falls through to the full check."""
    import sqlite3
    turn = "an agent turn is running"
    for reason, sql in (
        (turn, "SELECT 1 FROM orchestration_v2_projection_runs "
         "WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting') "
         "AND completed_at IS NULL AND requested_at > ? LIMIT 1"),
        (turn, "SELECT 1 FROM orchestration_v2_projection_provider_turns "
         "WHERE status IN ('starting','running','waiting') AND status = 'running' "
         "AND completed_at IS NULL AND started_at > ? LIMIT 1"),
        ("a command, tool or subagent is running",
         "SELECT 1 FROM orchestration_v2_projection_turn_items "
         "WHERE type IN ('command_execution', 'dynamic_tool', 'subagent') "
         "AND status IN ('pending', 'running', 'waiting') AND updated_at > ? LIMIT 1"),
    ):
        try:
            # Do not scan older installations' tables twice.
            plan = con.execute("EXPLAIN QUERY PLAN " + sql, (old,))
            if any("SCAN " in row[3] and "USING" not in row[3] for row in plan):
                continue
            if con.execute(sql, (old,)).fetchone():
                return reason
        except sqlite3.Error:
            continue
    return ""


def t3_db_work(db=None, now=None, *, first_busy=False):
    """(reasons T3 is working, last time work started or ended, last time a client connected) from a read-only look
    at T3's database. A table this T3 version doesn't have counts as nothing. Other trouble counts as working.
    Maintenance only needs one live reason. In that case the tick records work at now and keeps its
    previous client timestamp. Calls asking for every reason still get the actual timestamps."""
    import sqlite3
    db, now = db or t3_db_path(), now or time.time()
    if not os.path.exists(db):
        return [], 0, 0
    # A progress handler cannot interrupt a blocked disk read. Avoid pinning
    # the chat WAL at all while the machine is already waiting for storage.
    if first_busy and sb.read_psi("io").get("full", 0) >= 25:
        return ["disk is busy, idle check deferred"], now, 0
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t))  # noqa: E731
    done = ", ".join(f"'{x}'" for x in T3_DONE)
    old = iso(now - T3_STALE)
    turn = "an agent turn is running"
    checks = [
        (turn, "SELECT 1 FROM orchestration_v2_projection_runs "
         f"WHERE status NOT IN ({done}) AND completed_at IS NULL AND requested_at > ?", (old,)),
        (turn, "SELECT 1 FROM orchestration_v2_projection_provider_turns "
         "WHERE status IN ('starting','running','waiting') AND status = 'running' AND completed_at IS NULL AND started_at > ?", (old,)),
        # Filter in T3's covering (thread_id, type, status) index before touching large item payloads.
        ("a command, tool or subagent is running", "SELECT 1 FROM orchestration_v2_projection_turn_items "
         "WHERE rowid IN (SELECT rowid FROM orchestration_v2_projection_turn_items "
         f"WHERE type IN ('command_execution', 'dynamic_tool', 'subagent') AND status NOT IN ({done})) "
         "AND updated_at > ?",
         (old,)),
        ("a subagent is running", "SELECT 1 FROM orchestration_v2_projection_subagents "
         f"WHERE status NOT IN ({done}) AND completed_at IS NULL AND updated_at > ?", (old,)),
        ("an agent is waiting for an answer", "SELECT 1 FROM orchestration_v2_projection_runtime_requests "
         f"WHERE status NOT IN ({done}) AND resolved_at IS NULL AND created_at > ?", (old,)),
        ("a new thread is being set up", "SELECT 1 FROM orchestration_v2_thread_launch_workflows "
         f"WHERE status NOT IN ({done}, 'committed', 'succeeded') AND updated_at > ?", (old,)),
        ("a scheduled task is due", "SELECT 1 FROM scheduled_tasks WHERE enabled = 1 AND next_run_at BETWEEN ? AND ?",
         (iso(now - 300), iso(now + 1800))),
    ]
    out, last_work, last_client = [], 0, 0
    # SQLite's busy timeout only covers locks. An old schema or a cold index can
    # keep a read snapshot alive through many writes, holding back WAL recycling.
    # Give routine maintenance a cooperative budget, then leave the server alone.
    deadline = time.monotonic() + 2 if first_busy else None
    deferred = (["idle check took too long"], now, 0)
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=1 if first_busy else 10)
    except sqlite3.Error as ex:
        return [f"can't read T3's database ({ex})"], now, 0
    try:
        if deadline is not None:
            con.set_progress_handler(lambda: int(time.monotonic() >= deadline), 512)
            live = _live_t3_work(con, old)
            if live:
                return [live], now, 0
        for what, sql, args in checks:
            if deadline is not None and time.monotonic() >= deadline:
                return deferred
            try:
                if con.execute(sql + " LIMIT 1", args).fetchone() and what not in out:
                    out.append(what)
            except sqlite3.Error as ex:
                if "no such column: rowid" in str(ex) or ("no such table" not in str(ex) and "no such column" not in str(ex)):
                    out.append(f"can't tell whether {what.split(' is ')[0]} is running ({ex})")
        for sql in ("SELECT max(max(requested_at, coalesce(completed_at, ''))) FROM orchestration_v2_projection_runs",
                    "SELECT max(max(started_at, coalesce(completed_at, ''))) FROM orchestration_v2_projection_provider_turns"):
            if deadline is not None and time.monotonic() >= deadline:
                return deferred
            try:
                last_work = max(last_work, iso_ts(con.execute(sql).fetchone()[0]))
            except sqlite3.Error as ex:
                if "no such table" not in str(ex) and "no such column" not in str(ex):
                    out.append(f"can't verify the last agent activity ({ex})")
        try:
            last_client = iso_ts(con.execute("SELECT max(last_connected_at) FROM auth_sessions "
                                             "WHERE revoked_at IS NULL").fetchone()[0])
        except sqlite3.Error as ex:
            if "no such table" not in str(ex) and "no such column" not in str(ex):
                out.append(f"can't verify the last client activity ({ex})")
    finally:
        con.close()
    if deadline is not None and time.monotonic() >= deadline:
        return deferred
    return out, last_work, last_client


def t3_agents_cgroup():
    """T3 starts each agent session, terminal and preview browser in its own scope under app-t3code.slice."""
    uid = ME.pw_uid
    return f"{sb.CGROUP_ROOT}/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/app-t3code.slice"




def t3_proc_work(cg=None):
    """Reasons from T3's process tree: commands an agent session still runs (Claude Code's background jobs and
    watchers outlive the turn in T3's database) and programs other than a shell in T3's terminals."""
    cg = cg or t3_agents_cgroup()
    agent_cmds, terminal = [], 0
    for root, _, files in os.walk(cg):
        if "cgroup.procs" not in files:
            continue
        name = os.path.basename(root)
        is_term = name.startswith("t3code-terminal-")
        try:
            pids = open(os.path.join(root, "cgroup.procs")).read().split()
        except OSError:
            continue
        for pid in pids:
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read(4096)
                with open(f"/proc/{pid}/comm") as f:
                    comm = f.read().strip()
            except OSError:
                continue
            if is_term and comm not in sb.SHELLS:
                terminal += 1
            elif not is_term and b"/shell-snapshots/snapshot-" in cmd:
                agent_cmds.append(int(pid))
    out = []
    if agent_cmds:
        procs = sb.process_table()
        names = sorted({sb.program_of(p, procs) for p in agent_cmds} - {"", *sb.SHELLS})
        out.append("commands an agent started are still running" + (f" ({', '.join(names[:3])})" if names else ""))
    if terminal:
        out.append("a program is running in a T3 terminal")
    return out


def t3_old_active():
    return sctl("is-active", T3_OLD, capture=True).stdout.strip() in ("active", "activating", "reloading")


def t3_http_ok(host, port):
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{host}:{port}/api/auth/session", timeout=5) as r:
            return r.status == 200
    except (OSError, ValueError):
        return False


def t3_migration(db):
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=10)
        try:
            return con.execute("SELECT max(migration_id) FROM effect_sql_migrations").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def t3_backup(db, dest):
    """A consistent copy of T3's database while it runs (SQLite's online backup), owner-only."""
    import sqlite3
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    src = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)


def t3_stage(db):
    """Download the T3 version the box runs (touches no database) and ask it whether it can open this one.
    Returns (version, problem)."""
    env = dict(user_env(), T3CODE_HOME=os.path.join(HOME, ".t3"))
    try:
        r = subprocess.run(["/usr/local/bin/t3", "--version"], env=env, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as ex:
        return "", f"couldn't download T3 ({ex})"
    vers = sb.T3_VERSION_RE.findall(r.stdout)
    if r.returncode != 0 or not vers:
        return "", "couldn't download T3: " + (r.stdout + r.stderr)[-300:]
    ver = vers[-1]
    binary = os.path.join(HOME, ".t3", "runtime", "versions", ver, "t3")
    if not os.path.exists(db):
        return ver, ""
    try:
        p = subprocess.run([binary, "__service-preflight", "--database-path", db, "--launcher-protocol", "4"],
                           env=env, capture_output=True, text=True, timeout=300)
        res = json.loads((p.stdout.strip().splitlines() or ["null"])[-1])
    except (OSError, subprocess.SubprocessError, ValueError) as ex:
        return "", f"T3 {ver} couldn't check the database ({ex})"
    if not isinstance(res, dict) or res.get("status") != "ready":
        return "", f"T3 {ver} can't open this database yet: {str((res or {}).get('reason') or res)[:300]}"
    return ver, ""


def t3_retire(out, port):
    """This account was the owner account and isn't any more: its T3 gives the owner T3 port up. Stopped and disabled, so
    it doesn't come back at boot; ~/.t3 and everything else stays. The mark keeps t3code.service off too."""
    sctl("disable", "--now", T3_SOCKET, capture=True)
    sctl("stop", T3_PROXY, T3_UNIT, capture=True)
    os.makedirs(os.path.dirname(T3_RETIRED_MARK), exist_ok=True)
    sb.write_json(T3_RETIRED_MARK, {"at": int(time.time()), "port": port}, mode=0o600)
    out.update(state="off", action="retired",
               why=f"no longer the owner account: its T3 gave up port {port} for the owner T3 (data kept)")
    return out


def t3_move_owner(plan):
    """The owner T3's one-time move from t3code.service to sb-t3 (see the comment above). Returns "" or the problem;
    on a problem t3code.service is running again."""
    db = t3_db_path()
    ver, why = t3_stage(db)
    if why:
        return why
    rt = sb.read_json(os.path.join(HOME, ".t3", "userdata", "server-runtime.json"), {}) or {}
    listen = "all" if str(rt.get("host") or "") in ("0.0.0.0", "::", "") and rt else "tailscale"
    mig_before = t3_migration(db)
    if os.path.exists(db):
        t3_backup(db, T3_BACKUP)
    os.makedirs(os.path.dirname(T3_MANAGED_MARK), exist_ok=True)
    sb.write_json(T3_OWNER_JSON, {"listen": listen, "moved": int(time.time()), "from": rt.get("serverVersion") or ""},
                  mode=0o600)
    # one of the two always starts at boot: sb-t3.socket is on before t3code.service is kept from starting
    open(T3_MANAGED_MARK, "w").close()
    host, port, env = t3_env()
    os.makedirs(os.path.dirname(T3_OLD_DROPIN), exist_ok=True)
    with open(T3_OLD_DROPIN, "w") as f:
        f.write(f"# {BRAND} runs this T3 Code as {T3_UNIT} (`box t3`). Delete this file and\n"
                f"# {T3_MANAGED_MARK} to give it back to T3's own service.\n"
                f"[Unit]\nConditionPathExists=!{T3_MANAGED_MARK}\n")
    t3_write_units(host, env)
    sctl("daemon-reload", capture=True)
    sctl("stop", T3_OLD, capture=True)
    sctl("disable", T3_OLD, capture=True)
    try:  # T3 refuses to start outside its service while this says a restart of it is pending
        os.unlink(os.path.join(HOME, ".t3", "runtime", ".restart-pending"))
    except OSError:
        pass
    for _ in range(30):  # the old server lets go of the port and the database
        if not listening(host, port) and not listening("127.0.0.1", port):
            break
        time.sleep(1)
    sctl("reset-failed", T3_UNIT, T3_SOCKET, capture=True)
    sctl("enable", "--now", T3_SOCKET, capture=True)
    r = sctl("start", T3_UNIT, capture=True)  # returns once it answers (ExecStartPost), or fails
    why = "" if r.returncode == 0 else f"{T3_UNIT} didn't start: {(r.stderr or '').strip()[-300:]}"
    if not why:
        for i in range(3):
            if i:
                time.sleep(3)
            if not t3_http_ok(host, port):
                why = f"T3 doesn't answer on {host}:{port} through {T3_SOCKET}"
                break
    if not why:
        return ""
    # back to T3's own service, with the database as it was if the new version changed it
    sctl("stop", T3_PROXY, T3_UNIT, capture=True)
    sctl("disable", "--now", T3_SOCKET, capture=True)
    for path in (T3_MANAGED_MARK, T3_OLD_DROPIN):
        try:
            os.unlink(path)
        except OSError:
            pass
    sctl("daemon-reload", capture=True)
    if os.path.exists(T3_BACKUP) and t3_migration(db) != mig_before:
        for ext in ("-wal", "-shm"):
            try:
                os.unlink(db + ext)
            except FileNotFoundError:
                pass
        shutil.copyfile(T3_BACKUP, db + ".sb-restore")
        os.replace(db + ".sb-restore", db)
        why += f"; the database was put back (T3 {ver} had migrated it)"
    sctl("reset-failed", T3_OLD, capture=True)
    sctl("enable", "--now", T3_OLD, capture=True)
    return why


def t3_prune_runtimes(keep):
    """Remove ~/.t3/runtime/versions/* no process runs and that aren't in `keep` (T3 prunes its own on start, but
    keeps whatever t3code.service names: the owner account's launcher pinned at install time held ~260 MB)."""
    base = os.path.join(HOME, ".t3", "runtime", "versions")
    used = set()
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                exe = os.readlink(f"/proc/{pid}/exe")
            except OSError:
                continue
            if exe.startswith(base + "/"):
                used.add(exe[len(base) + 1:].split("/", 1)[0])
    freed = []
    for v in os.listdir(base) if os.path.isdir(base) else []:
        if v not in used and v not in keep and sb.T3_VERSION_RE.fullmatch(v):
            shutil.rmtree(os.path.join(base, v), ignore_errors=True)
            freed.append(v)
    return freed


def t3_lost(now=None):
    """What is wrong when this account's T3 lost its threads, or the other T3 the public site opens for the owner did, else ""."""
    homes = [None]
    if is_t3_owner() and sb.owner_site_t3(CFG)[1]:
        homes.append(sb.owner_site_t3(CFG)[1])
    return next((w for w in (sbt3guard.check(HOME, h, now) for h in homes) if w), "")[:400]


def t3_tick(plan, now=None):
    """One tick for this account (see the comment above). Returns the record root keeps in t3.json."""
    now = now or time.time()
    target = str(plan.get("target") or "")
    quiet = max(60, int(plan.get("quiet_min") or 20) * 60)
    idle_s = max(0.0, float(plan.get("idle_hours") or 0)) * 3600
    out = {"state": "none", "version": "", "target": target, "action": "", "why": "", "clients": 0, "busy": [],
           "idle_min": 0, "owner": is_t3_owner()}
    if not shutil.which("t3") or not sb.tailscale_ip4():
        return out
    if owner_t3_fresh():   # a new machine: the owner T3 starts out under `box t3`, waking on its port
        host, _port, env = t3_env()
        t3_write_units(host, env)
        sctl("daemon-reload", capture=True)
        sctl("enable", "--now", T3_SOCKET, capture=True)
        out["action"], out["why"] = "set-up", "the owner T3 runs under box t3 from the start"
    out["lost"] = t3_lost(now)
    st = sb.read_json(T3_TICK_STATE, {}) or {}
    work = t3_proc_work()
    if plan.get("busy_cpu"):
        work.append("an agent is using the CPU")
    if work:
        last_work, last_client = now, 0
    else:
        work, last_work, last_client = t3_db_work(now=now, first_busy=True)
        # A command may have started during the database check.
        if not work:
            work = t3_proc_work()
    out["busy"] = work

    def save(**kw):
        st.update(kw)
        os.makedirs(os.path.dirname(T3_TICK_STATE), exist_ok=True)
        sb.write_json(T3_TICK_STATE, st, mode=0o600)

    if not is_friend() and os.path.exists(T3_MANAGED_MARK):
        own = sb.owner_account(CFG)  # only a real, different owner account here takes the port over
        if own is not None and own.pw_uid != ME.pw_uid and not os.path.exists(T3_RETIRED_MARK):
            return t3_retire(out, owner_t3_ports()[0])
        if is_t3_owner() and os.path.exists(T3_RETIRED_MARK):  # the owner account again: its T3 comes back
            os.unlink(T3_RETIRED_MARK)
            sctl("enable", "--now", T3_SOCKET, capture=True)
            out.update(action="woke", why="this is the owner account again")
    if is_t3_owner() and not t3_ports():  # still T3's own t3code.service
        if not t3_old_installed():
            return out
        rt = t3_runtime_info()
        out.update(state="legacy" if t3_old_active() else "off", version=t3_running_version())
        seen = max(last_work, st.get("work_ts", 0), now if work else 0)
        save(work_ts=seen, first_ts=st.get("first_ts") or now)
        quiet_for = now - max(seen, st["first_ts"])  # a full quiet stretch watched by the tick itself, too
        out["idle_min"] = int(quiet_for // 60)
        if work or quiet_for < quiet:
            out["why"] = "waiting for a quiet moment to move it to box t3"
            return out
        if now - st.get("move_failed", 0) < T3_MOVE_RETRY and st.get("move_target") == target:
            out["why"] = f"the last move failed ({st.get('move_why', '')[:200]}); trying again later"
            return out  # each try restarts the owner T3: once a day, or sooner when the box gets a new version
        why = t3_move_owner(plan)
        if why:
            save(move_failed=int(now), move_why=why[:300], move_target=target)
            out.update(action="move-failed", why=why[:300])
            return out
        out.update(action="moved", state="running", version=t3_running_version() or target,
                   why=f"from t3code.service {rt.get('serverVersion') or ''}".strip())
        out["freed"] = t3_prune_runtimes({out["version"], target})
        save(work_ts=0, client_ts=now, first_ts=now)
        return out
    if not t3_ports():
        return out
    host, port, env = t3_env()
    inner = int(env["T3CODE_PORT"])
    t3_write_units(host, env)  # current unit files (a change applies at T3's next start; nothing restarts here)
    if not t3_up(host, env):
        wakes = sctl("is-active", T3_SOCKET, capture=True).stdout.strip() == "active"
        if not wakes and not out["lost"] and t3_revive():
            wakes = True
            out.update(action="revived", why="it had failed too often and was given up on")
        out["state"] = "asleep" if wakes else "off"
        t3_id_renew_pending()
        if wakes and t3_db_state()[1]:  # scheduled tasks: T3 skips a fixed-time run it was down for
            t3_ensure(host, port, env, quiet=True)
            out.update(action="woke", why="scheduled tasks are on", state="running")
        save(work_ts=0, client_ts=0)
        return out
    out.update(state="running", version=t3_running_version())
    out["clients"] = clients = sb.tcp_clients(inner)
    started = iso_ts(t3_runtime_info().get("startedAt")) or now
    work_ts = max(last_work, st.get("work_ts", 0), now if work else 0, started)
    client_ts = max(last_client, st.get("client_ts", 0), now if clients else 0, started)
    save(work_ts=work_ts, client_ts=client_ts)
    out["idle_min"] = int((now - max(work_ts, client_ts)) // 60)
    if out["owner"] and (now - st.get("connect_ts", 0) >= CONNECT_EVERY or st.get("connect_bad")):
        out["connect"] = t3_connect_state()   # None: not linked
        save(connect_ts=now, connect_bad=(out["connect"] or {}).get("ok") is False)
    if work:
        return out
    if target and out["version"] and out["version"] != target and now - work_ts >= quiet:
        t3_write_units(host, env)  # a changed unit (the owner account's env, a port) applies with this restart
        r = sctl("restart", T3_UNIT, capture=True)  # the socket stays: open tabs and apps reconnect by themselves
        new = t3_running_version()
        out.update(action="restarted" if r.returncode == 0 else "restart-failed", version=new or out["version"],
                   why=f"from {out['version']}" if r.returncode == 0 else (r.stderr or "").strip()[-300:])
        if r.returncode == 0:
            out["freed"] = t3_prune_runtimes({new, target})
        save(work_ts=now, client_ts=now)
        return out
    if (idle_s and not plan.get("hackathon") and not clients and not t3_db_state()[1]
            and now - max(work_ts, client_ts) >= idle_s):
        sctl("stop", T3_PROXY, T3_UNIT, capture=True)  # the socket stays: the next visit wakes it
        sctl("reset-failed", T3_UNIT, capture=True)  # older units count T3's exit code on a stop as a failure
        t3_id_renew_pending()
        m = out["idle_min"]
        out.update(action="asleep", state="asleep",
                   why="no client and no work for " + (f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"))
        save(work_ts=0, client_ts=0)
    return out


CONNECT_EVERY = 3500   # hourly; every tick while it is unreachable, so "it works again" is known soon


def t3_connect_state():
    """Can other devices reach this T3 through T3 Connect? T3 knows (it asks for its own public address): {"ok", "cause"},
    None when it isn't linked. About a second."""
    import sbwarn
    try:
        r = subprocess.run(["t3", "connect", "status", "--json"], capture_output=True, text=True, errors="replace",
                           timeout=60, stdin=subprocess.DEVNULL, env=dict(user_env(), T3CODE_TELEMETRY_ENABLED="false"))
    except (OSError, subprocess.SubprocessError):
        return None
    return sbwarn.connect_answer(r.stdout)


def t3_agents_weight():
    """Re-assert equal CPU weight for T3's agents (T3 may lower it again after a restart we didn't start)."""
    r = sctl("show", T3_AGENTS_SLICE, "-p", "CPUWeight", "--value", capture=True)
    now = (r.stdout or "").strip()
    if now and now not in (str(T3_AGENTS_WEIGHT), "[not set]"):
        sctl("set-property", "--runtime", T3_AGENTS_SLICE, f"CPUWeight={T3_AGENTS_WEIGHT}",
             f"IOWeight={T3_AGENTS_WEIGHT}", capture=True)
        return True
    return False


def cmd_busy(a):
    """Work this account's T3 has going, as a JSON list (lib/sbbusy.py asks before an install or a restart). A question
    waiting for the person isn't work, nor is a scheduled task until it runs (one every half hour is always due soon)."""
    why = [w for w in t3_db_work(first_busy=True)[0] if w not in ("an agent is waiting for an answer", "a scheduled task is due")]
    print(json.dumps(why + [w for w in t3_proc_work() if "agent" in w]))


def cmd_t3_tick(a):
    try:
        t3_agents_weight()
    except OSError:
        pass
    try:  # work in progress here is saved to its own machine every minute; the timer for that doesn't survive a restart
        import sbworkspace
        if sbworkspace.live(HOME):
            sbworkspace.start_timer(HOME)
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "workspaces, in the T3 tick")
    try:  # the person's own skills repo: hourly, or daily while a webhook brings pushes (lib/sbskillsrepo.py)
        if skills_repo_conf()["repo"]:
            before = int((sb.read_json(skills_repo_paths()[2], {}) or {}).get("ts") or 0)
            st = skills_repo_sync()
            if int(st.get("ts") or 0) != before:  # it pulled: a webhook may have gone missing meanwhile
                hook = st.get("hook") or {}
                if not hook.get("ok") and time.time() - int(hook.get("ts") or 0) > 86400:
                    hook = skills_repo_hook_ensure(st["repo"])
                if hook.get("ok") and hook.get("seen"):  # and keeps the other machines on a daily pull too
                    skills_repo_nudge(sorted(fed_peers()))
        elif not os.path.exists(skills_repo_paths()[0]):  # never chosen ("off" is a choice): their own LOGIN/skills
            repo = skills_repo_guess()
            if repo:  # ts=1: any choice the person makes, on any machine, wins over this guess
                skills_repo_set(repo, ts=1)
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "skills repo, in the T3 tick")
    try:  # ChatGPT / Google sign-ins shared between machines: the newest to the rest of the group
        account_tick()
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "shared sign-ins, in the T3 tick")
    try:  # crashes in treehouse itself: the rules for every watcher; one agent thread fixes them (owner only)
        sbcrash.sync_rules(sb.SHARE_DIR, HOME)
        if is_t3_owner():
            crash_tick()
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "crash fixes, in the T3 tick")
    try:  # problems on the machines, one agent thread each (owner only, main machine, off unless PROBLEM_AGENT)
        if is_t3_owner():
            problems_tick()
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "problems for the agent, in the T3 tick")
    try:  # each account handles only its local service reports
        steward_tick()
    except Exception as ex:  # noqa: BLE001
        sbcrash.note("box", ex, "service problems in the T3 tick")
    try:  # a maintainer's own repairs, only where they turned that on
        sbhealmerge.tick(HOME)
    except Exception as ex:  # noqa: BLE001
        sbcrash.note("box", ex, "merging repairs, in the T3 tick")
    try:  # remote-recovery alerts that root couldn't hand over right away
        machine_trouble()
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "machine trouble, in the T3 tick")
    try:  # usage-aware subscription router & failed-thread watcher (off/report-only by default)
        import sbrouterusage
        if sbrouterusage.router_enabled(CFG, HOME) or sbrouterusage.successor_enabled(CFG, HOME):
            sbrouterusage.refresh_usage(HOME)
            import sbroutermoves
            sbroutermoves.tick(HOME, CFG)
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "subscription router, in the T3 tick")
    try:  # delegates that a usage limit stopped: no restart of work that was cancelled or handed over
        import sbpause
        sbpause.sweep(HOME, far=sbpause.Far(sb, CFG, ME.pw_name, HOME))
    except Exception as ex:  # noqa: BLE001 - never in the way of T3's tick
        sbcrash.note("box", ex, "delegates at a usage limit, in the T3 tick")
    try:
        plan = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        plan = {}
    print(json.dumps(t3_tick(plan if isinstance(plan, dict) else {})))


def cmd_agent_check(a):
    """`box check`, and the same for the janitor (lib/sbagentcheck.py)."""
    import sbagentcheck as ac

    def t3():
        if not t3_ports():
            return ac.item("t3", "not-tried", "this account has no T3 here that treehouse runs")
        host, _, env = t3_env()
        if not t3_up(host, env):
            return ac.item("t3", "not-tried", "it is asleep, and starts when somebody opens it")
        return ac.item("t3", "ok") if t3_http_ok(host, int(t3_live_env(host, env)["T3CODE_PORT"])) else \
            ac.item("t3", "failed", "it runs, but doesn't answer")
    if not a.quiet and not a.json:
        print("Trying what agents need here. This takes up to a minute.", flush=True)
    names = [n for n in tools() if n not in ("claude", "codex", "antigravity", "opencode")]
    r = ac.check(HOME, ME.pw_name, ME.pw_uid, [*names, "box"], t3, ac.box_command())
    print(json.dumps({"results": r}) if a.json else ac.text(r))
    if not a.quiet:
        sys.exit(1 if any(x["state"] == "failed" for x in r) else 0)
