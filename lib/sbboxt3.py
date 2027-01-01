"""T3 Code for this account: `box t3`, its units, pairing and the links to the T3 app."""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse

import sbcommon as sb
import sbconnect
import sbt3guard
from sbboxcore import (
    BRAND, CFG, HOME, ME, T3_PROXY, T3_UNIT, UNIT_DIR, fed_ssh, fmt_ts, is_friend, me_box, portal_url, ports,
    projects_peers, sctl, sd_escape, user_env)


def cmd_t3_wake(a):
    """The janitor's check on a stopped (e.g. rebooted) T3: scheduled tasks on = start it, so they run on time."""
    woke = False
    if shutil.which("t3") and t3_ports() and sb.tailscale_ip4() and t3_db_state()[1]:
        host, port, env = t3_env()
        if not t3_up(host, env):
            t3_ensure(host, port, env, quiet=True)
            woke = True
    print(json.dumps({"woke": woke}))


# ---------- T3 Code (web UI for agents) ----------

T3_SOCKET = "sb-t3.socket"        # holds the friend's T3 port; the first connection starts T3 (e.g. after a reboot)

T3_OLD = "t3code.service"         # T3's own boot service (`t3 up`, the desktop app): the owner T3 before the move
T3_MANAGED_MARK = os.path.join(HOME, ".sharedbox", "t3-managed")  # the owner T3 runs as sb-t3; t3code.service can't
T3_OLD_DROPIN = os.path.join(UNIT_DIR, T3_OLD + ".d", "sb-managed.conf")
T3_OWNER_JSON = os.path.join(HOME, ".sharedbox", "t3-owner.json")  # {"listen": "all"|"tailscale", "moved": ts}
T3_TICK_STATE = os.path.join(HOME, ".sharedbox", "t3-tick.json")   # last time work/clients were seen (the tick)
# The owner account changed (OWNER_T3_USER, or the first ADMIN_USERS): this account's T3 held the owner T3 port, which
# the new owner T3 needs, so the tick stops and disables it here (its data is kept). Back to being the owner: on.
T3_RETIRED_MARK = os.path.join(HOME, ".sharedbox", "t3-retired")
T3_BACKUP = os.path.join(HOME, ".t3", "sb-backup", "statev2-before-move.sqlite")
PROXYD = "/usr/lib/systemd/systemd-socket-proxyd"


# T3 Code starts on the first connection (after a reboot, or after `box t3 stop`), so it's always "there" for
# the T3 app and the browser:
#   sb-t3.socket        listens on the friend's T3 port (first port of their block, what everyone connects to)
#   sb-t3-proxy.service started by that socket; forwards to T3 on the last port of the block (same address,
#                       so T3 still runs as a remote-reachable server: binding loopback instead would make it
#                       refuse pairing links and revoke every paired device)
#   sb-t3.service       T3 itself; counts as started only once it answers, so a first connection just waits


def t3_db_state():
    """(agent turn running, scheduled tasks on) from a read-only look at T3's own database. An agent waiting on a
    slow download or a CI run barely uses CPU; scheduled tasks only fire while T3 runs (T3 skips a fixed-time
    run it was down for), and only those that can still fire count (t3_tasks_on). A database that can't be opened
    = (False, False): the other checks still apply."""
    import sqlite3
    db = os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "statev2.sqlite")
    if not os.path.exists(db):
        return False, False
    running = scheduled = False
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=5)
        try:
            day_ago = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 86400))
            try:  # a 'running' turn older than a day is a leftover from a crash
                running = bool(con.execute(
                    # The IN predicate selects T3's live-turn partial index. Keep the narrower status check.
                    "SELECT 1 FROM orchestration_v2_projection_provider_turns "
                    "WHERE status IN ('starting','running','waiting') AND status = 'running' "
                    "AND completed_at IS NULL AND started_at > ? LIMIT 1", (day_ago,)).fetchone())
            except sqlite3.Error:
                pass
            scheduled = t3_tasks_on(con)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return running, scheduled


# A one-time task that already ran stays enabled with no next run; T3 never fires it again, so it must not keep T3
# awake. T3's scheduler fires only enabled rows with a next_run_at; webhook tasks have none and arrive through T3's
# relay connection, so they count as on. Anything else this check can't read counts as on (unknown is never idle).
T3_TASKS_ON = ("SELECT 1 FROM scheduled_tasks WHERE enabled = 1 AND (next_run_at IS NOT NULL "
               "OR schedule_json NOT LIKE '%\"type\":\"once\"%') LIMIT 1")


def t3_tasks_on(con):
    """Can any of T3's scheduled tasks still fire? (con: T3's database, read-only.) No table = no tasks."""
    import sqlite3
    for sql in (T3_TASKS_ON, "SELECT 1 FROM scheduled_tasks WHERE enabled = 1 LIMIT 1"):  # older layouts: any enabled
        try:
            return bool(con.execute(sql).fetchone())
        except sqlite3.Error as ex:
            if "no such table" in str(ex):
                return False
    return True


def t3_app_sessions():
    """The T3 apps (desktop, or paired by the setup prompt: "<user> T3 app", see portal_t3) that are connected to
    this friend's T3 right now: not revoked, not expired (T3 sessions last 30 days). Newest first, as dicts with
    os, ip (the laptop's Tailscale IP as the machine saw it), version and last (date it last connected).
    A read-only look at T3's database; trouble = []."""
    import sqlite3
    db = os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "statev2.sqlite")
    if not os.path.exists(db):
        return []
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(auth_sessions)")}
            want = [c for c in ("client_os", "client_ip_address", "client_app_version", "last_connected_at",
                                "client_surface", "expires_at") if c in cols]
            rows = con.execute(f"SELECT {', '.join(['client_label'] + want)} FROM auth_sessions "
                               "WHERE revoked_at IS NULL", ()).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        r = dict(zip(["client_label"] + want, row))
        if r["client_label"] != f"{ME.pw_name} T3 app" and r.get("client_surface") != "desktop":
            continue
        if r.get("expires_at") and r["expires_at"] <= now:
            continue
        out.append({"os": r.get("client_os") or "", "ip": r.get("client_ip_address") or "",
                    "version": r.get("client_app_version") or "", "last": (r.get("last_connected_at") or "")[:10]})
    return sorted(out, key=lambda a: a["last"], reverse=True)


def t3_app_paired():
    """Has the T3 app on a laptop actually connected (and is that session still valid)?"""
    return bool(t3_app_sessions())


def is_t3_owner():
    """This is the owner account (OWNER_T3_USER, default the first ADMIN_USERS), not a friend's."""
    pw = sb.owner_account(CFG)
    return bool(pw) and pw.pw_uid == ME.pw_uid and not is_friend()


def owner_t3_ports():
    """(public, inner) for the owner T3: OWNER_T3_PORT (default 3773, T3's own default, so paired apps keep
    working) and OWNER_T3_INNER_PORT (default the next port)."""
    pub = CFG.get("OWNER_T3_PORT", "").strip()
    pub = int(pub) if pub.isdigit() else 3773
    inner = CFG.get("OWNER_T3_INNER_PORT", "").strip()
    return pub, int(inner) if inner.isdigit() else pub + 1


def t3_ports():
    """(public, inner) ports of this account's T3 under `box t3`: a friend's block (first, last), the owner T3's once it
    has moved from T3's own t3code.service (T3_MANAGED_MARK), else None."""
    if is_friend():
        return ports()
    if is_t3_owner() and os.path.exists(T3_MANAGED_MARK):
        return owner_t3_ports()
    return None


def t3_service_env():
    """KEY=VALUE lines of ~/.t3/service.env (what T3's own boot service gave its server, e.g. DOCKER_HOST): the
    owner account's sb-t3 keeps them. Host and port come from `box t3`."""
    out = {}
    try:
        with open(os.path.join(HOME, ".t3", "service.env")) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if (sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and re.fullmatch(r"[^\s'\"\\]*", v)
                        and k not in ("T3CODE_HOST", "T3CODE_PORT", "T3CODE_HOME", "T3_BOOT_SERVICE_UNIT")):
                    out[k] = v
    except OSError:
        pass
    return out


def t3_env():
    """(tailscale ip, public T3 port, env for `t3 serve`/`t3 pair`). T3 itself listens on the inner port (a friend's
    block's last port; the owner T3's OWNER_T3_INNER_PORT)."""
    r = t3_ports()
    host = sb.tailscale_ip4()
    if not r or not host:
        sys.exit("box t3: needs a friend account (or the owner account, once its T3 has moved to `box t3`) and Tailscale "
                 "running on the machine")
    env = t3_service_env() if not is_friend() else {}
    env.update({"T3CODE_HOST": host, "T3CODE_PORT": str(r[1]), "T3CODE_PROJECT_ROOT": HOME, "T3CODE_NO_BROWSER": "1"})
    return host, r[0], env


def t3_legacy(host):
    """An older T3 (from before the socket) still running on the public port itself, without the socket?"""
    return (sctl("is-active", T3_SOCKET, capture=True).stdout.strip() != "active"
            and listening(host, t3_ports()[0]))


def t3_up(host, env):
    """Is T3 itself running (not just the socket that wakes it)?"""
    return listening(host, int(env["T3CODE_PORT"])) or t3_legacy(host)


def t3_live_env(host, env):
    """Env for talking to the running T3 (`t3 pair`): an older one listens on the public port."""
    return dict(env, T3CODE_PORT=str(t3_ports()[0])) if t3_legacy(host) else env


def public_t3_url(url, host, port):
    """`t3 pair` prints T3's own port; people connect to the public one: its https address on the machine's
    Tailscale name when served (sb.t3_https_origin), else http on the MagicDNS name (*.ts.net, which T3 0.1.13+
    accepts for machine-to-machine links unlike a bare 100.x IPv4), else http on the Tailscale IP."""
    u = urllib.parse.urlsplit(url)
    if not u.netloc:
        return url
    https = sb.t3_https_origin(port)
    if https:
        h = urllib.parse.urlsplit(https)
        return urllib.parse.urlunsplit(u._replace(scheme=h.scheme, netloc=h.netloc))
    dns = sb.ts_dns_name()
    return urllib.parse.urlunsplit(u._replace(netloc=f"{dns or host}:{port}"))


T3_SKEW = "ServerOwnsDatabaseError"  # `t3 pair` from a newer T3 than the server that's still running


def t3_pair_once(ttl, label, run_env):
    """(pairing URL or None, t3's output) from one `t3 pair`."""
    base_dir = run_env.get("T3CODE_HOME") or os.path.join(HOME, ".t3")
    r = subprocess.run(["t3", "pair", "--base-dir", base_dir, "--ttl", ttl, "--label", label], env=run_env,
                       capture_output=True, text=True, errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    url = next((ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if ln.startswith("Pairing URL:")), None)
    return url, r.stderr + r.stdout


def t3_move(host, env):
    """Restart T3 on the installed version and wait until it answers, never under a working agent. "" or why not."""
    if t3_db_state()[0]:
        return ("Your T3 on this machine is still running an older version, and an agent is working in it right now. It "
                "moves to the new version when it next restarts: try again once the agent has finished.")
    sctl("restart", T3_UNIT, capture=True)
    deadline = time.time() + 150
    while not t3_up(host, env):
        if time.time() > deadline:
            return "T3 is restarting on its new version. Try again in a minute."
        time.sleep(2)
    time.sleep(2)
    return ""


def t3_pair_run(host, env, ttl, label, run_env):
    """(pairing URL, "") or (None, why). T3 updates every night, but a running T3 keeps its version until it restarts,
    and a newer `t3 pair` refuses to touch the older server's database (ServerOwnsDatabaseError). Then, when no agent
    turn is running, restart T3 on the installed version and try once more; never under a working agent."""
    url, out = t3_pair_once(ttl, label, run_env)
    if url or T3_SKEW not in out:
        return url, "" if url else t3_error_line(out)
    why = t3_move(host, env)
    if why:
        return None, why
    url, out = t3_pair_once(ttl, label, run_env)
    return url, "" if url else t3_error_line(out)


def t3_pair(host, port, env, ttl="30m", label=None):
    url, why = t3_pair_run(host, env, ttl, label or f"{ME.pw_name} (box t3)", dict(os.environ, **env))
    if not url:
        sys.exit(f"box t3: T3 couldn't make a pairing link ({why or 'no output'}). Try again in a minute; "
                 "details: box t3 logs")
    return public_t3_url(url, host, port)


def listening(host, port):
    try:
        socket.create_connection((host, port), timeout=1).close()
        return True
    except OSError:
        return False


def foreign_listener(host, port):
    """Shell that ends with an error when another account's program listens on host:port (/proc/net/tcp: state 0A, the uid)."""
    a = "".join(f"{int(x):02X}" for x in reversed(host.split("."))) if host.count(".") == 3 else "-"
    return (f"while read -r _ l _ s _ _ _ u _; do [ \"$s\" = 0A ] && [ \"$u\" != \"$(id -u)\" ] && "
            f"case $l in {a}:{int(port):04X}|00000000:{int(port):04X}|{'0' * 32}:{int(port):04X}) exit 1;; esac; "
            "done < <(cat /proc/net/tcp /proc/net/tcp6 2>/dev/null); ")


def t3_write_units(host, env):
    """Write the T3, proxy and socket user units. True if any changed (then daemon-reload has run)."""
    public, inner = t3_ports()[0], env["T3CODE_PORT"]
    # the owner T3 keeps answering where T3's own service listened: every address (its LAN mode) or Tailscale's
    listen = str(public) if not is_friend() and (sb.read_json(T3_OWNER_JSON, {}) or {}).get("listen") == "all" \
        else f"{host}:{public}"
    # started = answering; gives up at once if T3 itself exited (a bad port, a database it can't open)
    # First: nobody else's program listens there (it took the port while T3 slept, and would get this account's sign-in)
    ready = (foreign_listener(host, inner) + f"for i in $(seq 600); do c=$(curl -s -o /dev/null -w %{{http_code}} --max-time 2 "
             f"http://{host}:{inner}/api/auth/session); [ \"$c\" = 200 ] && exit 0; "
             "[ -n \"$MAINPID\" ] && ! kill -0 \"$MAINPID\" 2>/dev/null && exit 1; sleep 0.5; done; exit 1")
    t3 = ["[Unit]", "Description=T3 Code (box t3; " + T3_SOCKET + " starts it)",
          "StartLimitIntervalSec=600", "StartLimitBurst=10", "",
          "[Service]", "WorkingDirectory=%h",
          "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin:%h/go/bin:%h/.cargo/bin",
          "Environment=T3CODE_TELEMETRY_ENABLED=false"]  # no usage telemetry from a shared box
    t3 += [f"Environment={k}={sd_escape(v)}" for k, v in env.items()]
    guard = f"/usr/local/bin/box _t3-guard; [ $? != {T3_LOST_EXIT} ]"   # never an empty T3 where it had threads (lib/sbt3guard.py)
    t3 += [f"ExecStartPre={sb.bash_path()} -c '{sd_escape(guard)}'",
           "ExecStart=/usr/local/bin/t3 serve",
           f"ExecStartPost={sb.bash_path()} -c '{sd_escape(ready)}'",  # started = answering (first start downloads T3)
           # T3 marks its agent slice CPUWeight=10 (servers get 100): under any contention agents got ~9% of the
           # CPU, ~2% with several busy jobs. Agents are the work here, so they get equal weight.
           f"ExecStartPost=-/usr/bin/systemctl --user set-property --runtime {T3_AGENTS_SLICE} "
           f"CPUWeight={T3_AGENTS_WEIGHT} IOWeight={T3_AGENTS_WEIGHT}",
           "TimeoutStartSec=330", "SuccessExitStatus=130 143 SIGTERM", "Restart=on-failure", "RestartSec=5", ""]
    proxy = ["[Unit]", "Description=T3 Code wake-up proxy", f"Requires={T3_UNIT}", f"After={T3_UNIT}",
             f"BindsTo={T3_UNIT}", "", "[Service]", f"ExecStart={PROXYD} {host}:{inner}", ""]
    sock = ["[Unit]", "Description=T3 Code port (wakes T3 on the first connection)", "",
            "[Socket]", f"ListenStream={listen}", "FreeBind=yes", f"Service={T3_PROXY}", "",
            "[Install]", "WantedBy=sockets.target", ""]
    os.makedirs(UNIT_DIR, exist_ok=True)  # the T3 tick calls this too, on an account that may have no user units yet
    changed = False
    for name, lines in ((T3_UNIT, t3), (T3_PROXY, proxy), (T3_SOCKET, sock)):
        path, body = os.path.join(UNIT_DIR, name), "\n".join(lines)
        try:
            same = open(path).read() == body
        except FileNotFoundError:
            same = False
        if not same:
            with open(path, "w") as f:
                f.write(body)
            changed = True
    if changed:
        sctl("disable", T3_UNIT, capture=True)  # older setups started T3 at boot; now the socket does, on demand
        sctl("daemon-reload", capture=True)
    return changed


def t3_ensure(host, port, env, quiet=False):
    """Make sure the T3 units are current, the socket is on, and T3 is starting. Doesn't wait for it."""
    if t3_legacy(host):
        return  # an older T3 is running (maybe mid-task): leave it; it switches over when it next restarts
    if t3_write_units(host, env) and not listening(host, int(env["T3CODE_PORT"])):
        # not running, or an older T3 holds the public port itself: start it the new way (a running T3 picks up
        # new settings at its next start; never restarted under a working agent)
        sctl("stop", T3_PROXY, T3_UNIT, capture=True)
        sctl("restart", T3_SOCKET, capture=True)
    sctl("enable", "--now", T3_SOCKET, capture=True)
    sctl("start", "--no-block", T3_UNIT, capture=quiet)


T3_LOST = ("T3's threads are gone: {lost}. T3 stays off, so that no empty one takes its place. Find the folder (moved, or on a "
           "drive that isn't there?) and put it back, or restore it (`box help backups`); T3 then starts by itself. Only when "
           "the person wants to begin again without their threads: `box t3 start --empty`.")


T3_LOST_EXIT = 75   # only this keeps T3 off: a check that breaks doesn't


def cmd_t3_guard(a):
    """Before sb-t3 starts T3. Trouble in the check itself never keeps T3 off."""
    try:
        lost = sbt3guard.check(HOME)
    except Exception as ex:  # noqa: BLE001
        print(f"couldn't check T3's history: {ex}", file=sys.stderr)
        return
    if lost:
        print(T3_LOST.format(lost=lost), file=sys.stderr)
        sys.exit(T3_LOST_EXIT)


def t3_revive():
    """T3 was given up on after failing too often, though nobody turned it off (`box t3 stop` disables the socket): try again."""
    if sctl("is-enabled", T3_SOCKET, capture=True).stdout.strip() != "enabled":
        return False
    sctl("reset-failed", T3_UNIT, T3_PROXY, T3_SOCKET, capture=True)
    sctl("start", T3_SOCKET, capture=True)
    return sctl("is-active", T3_SOCKET, capture=True).stdout.strip() == "active"


def owner_t3():
    """(host, port) of the owner T3 (OWNER_T3_PORT) when this is the owner account, else None."""
    pw, port = sb.owner_account(CFG), CFG.get("OWNER_T3_PORT", "").strip()
    if not pw or pw.pw_uid != ME.pw_uid or not port.isdigit():
        return None
    host = CFG.get("GATE_BACKEND_HOST") or "tailscale"
    return (sb.tailscale_ip4() or "127.0.0.1") if host == "tailscale" else host, int(port)


def cmd_t3(a):
    if a.action == "tell":
        import sbtell
        from sbboxcore import emit
        return emit(sbtell.send(sys.stdin), a.json)
    if a.action == "versions":
        return t3_versions(a)
    owner_t3_fresh()
    own = owner_t3() if is_t3_owner() and not t3_ports() else None
    if own or (is_t3_owner() and not t3_ports()):  # the owner T3 still runs as T3's own t3code.service
        host, port = own or (sb.tailscale_ip4() or "127.0.0.1", owner_t3_ports()[0])
        up = listening(host, port) or listening("127.0.0.1", port)
        move = (f"{BRAND} moves it to `box t3` (stable releases, sleeps when unused) the first time no agent has "
                f"worked in it for {sb.cfg_int(CFG, 'T3_RESTART_QUIET_MIN')} minutes.")
        if a.action == "status":
            pub = f"; on the public site: {sb.public_url(CFG)}/" if sb.public_url(CFG) and own else ""
            print(f"T3 (of the owner account, T3's t3code.service): {'running' if up else 'NOT running'} on port "
                  f"{port}{pub}. " + (move if t3_old_installed() else ""))
            return
        sys.exit(f"box t3 {a.action}: this is the owner account; its T3 still runs as T3's own t3code.service "
                 f"on port {port} ({'running' if up else 'not running'}). " + (move if t3_old_installed() else ""))
    if a.action == "phone":
        return t3_phone(a)
    if not shutil.which("t3"):
        sys.exit('T3 is not installed on this machine. Ask the owner: box request "install t3 (npm)"')
    host, port, env = t3_env()
    if a.action == "stop":  # fully off: no waking either, until `box t3` or the T3 button
        sctl("disable", "--now", T3_SOCKET, capture=True)
        sys.exit(sctl("stop", T3_PROXY, T3_UNIT).returncode)
    if a.action == "logs":
        os.execvp("journalctl", ["journalctl", "--user", "-u", T3_UNIT, "-u", T3_PROXY, "-n", "200", "--no-pager"])
    if a.action == "status":
        up = t3_up(host, env)
        wakes = sctl("is-active", T3_SOCKET, capture=True).stdout.strip() == "active"
        ver, target = t3_running_version() if up else "", sb.t3_box_version()
        state = ("running" + (f" {ver}" if ver else "") if up else "asleep (wakes when you open it)"
                 if wakes else "not running (`box t3` starts it)")
        if up and ver and target and ver != target:
            state += f"; moves to {target} the next time no agent has worked in it for " \
                     f"{sb.cfg_int(CFG, 'T3_RESTART_QUIET_MIN')} minutes"
        print(f"T3: {state} at http://{host}:{port}/\nEasiest way in: {portal_url()} → Open T3 in this browser")
        return
    if a.action == "app-link" and getattr(a, "all", False):  # every machine at once, for one laptop agent
        res = t3_app_fleet()
        if getattr(a, "json", False):
            print(json.dumps(res, indent=2))
        elif not res["ok"]:
            sys.exit("box t3 app-link --all: no machine gave a pairing link:\n" + "\n".join(
                f"  {m['box']}: {m.get('error') or '?'}" for m in res["machines"]))
        elif getattr(a, "prompt", False):
            print(fleet_setup_prompt(res))
        else:
            print("T3 app pairing links, one per machine (each works once, for 30 minutes). Open each ON THE LAPTOP "
                  "that has the T3 Code app and Tailscale, and click Confirm:\n")
            for m in res["machines"]:
                print(f"  {m['box']}: {m['app_link']}" if m.get("pair_url") else f"  {m['box']}: no link ({m.get('error')})")
            print("\nAn agent on that laptop should use `box t3 app-link --all --prompt` instead: it checks Tailscale and "
                  "reports per machine.")
        return
    # start (if needed) + pair
    if getattr(a, "empty", False):
        sbt3guard.forget(HOME)
    lost = "" if t3_up(host, env) else sbt3guard.check(HOME)
    if lost:
        sys.exit(T3_LOST.format(lost=lost))
    t3_ensure(host, port, env)
    if not t3_up(host, env):
        print("starting T3 (the first start downloads it, about 1 minute)…", file=sys.stderr)
    deadline = time.time() + 300
    while not t3_up(host, env):
        if time.time() > deadline:
            sys.exit("box t3: server did not come up; see `box t3 logs`")
        time.sleep(2)
    time.sleep(2)
    if a.action == "app-link":  # for the T3 app on the human's laptop (over Tailscale): one click there
        url = t3_pair(host, port, t3_live_env(host, env), label=f"{ME.pw_name} T3 app")
        link = sbconnect.t3_app_link(url)
        if getattr(a, "prompt", False):  # for an agent on the laptop: the dashboard's setup prompt (diagnose Tailscale, then pair)
            print(app_setup_prompt(url))
            return
        print(f"""
The T3 Code app pairing link (works once, for 30 minutes). Give it to the human to open ON THE LAPTOP
that has the T3 Code app (https://t3.codes) and Tailscale; the app asks "Add the backend at
{sbconnect.app_origin(url)}?" and they click Confirm:

  {link}

If it doesn't open the app: in the T3 app, Settings, Environments, Add environment, pick Remote link, paste this
whole link into Host (it fills in the pairing code too):

  {url}

If that laptop can't reach the machine, an agent there should follow `box t3 app-link --prompt` instead (it checks
Tailscale first).

T3_APP_LINK={link}
T3_PAIR_URL={url}""")
        return
    url = t3_pair(host, port, t3_live_env(host, env))
    print(f"""
T3 is running at http://{host}:{port}/ (only you can use it, after pairing)

Open this link in your browser within 30 minutes to pair it:

  {url}

Easiest from now on: open {portal_url()} on any device and click "Open T3 in this browser".
First time? Log in to your agent on that page too; T3 uses that login.
T3_PAIR_URL={url}""")


def t3_runtime_info():
    """~/.t3/userdata/server-runtime.json when the server it describes is still running as this account, else {}."""
    rt = sb.read_json(os.path.join(HOME, ".t3", "userdata", "server-runtime.json"), {}) or {}
    pid = rt.get("pid") if isinstance(rt, dict) else None
    try:
        if not isinstance(pid, int) or os.stat(f"/proc/{pid}").st_uid != ME.pw_uid:
            return {}
    except OSError:
        return {}
    return rt


def t3_running_version():
    v = str(t3_runtime_info().get("serverVersion") or "")
    return v if sb.T3_VERSION_RE.fullmatch(v) else ""


def owner_t3_fresh():
    """A new machine's owner never had T3's own t3code.service (nothing to move): their T3 runs under `box t3` from
    the start, like a friend's, on OWNER_T3_PORT. Marks it so, once; True when it did. Not while a T3 already runs
    as this account or anything holds the owner T3 ports: an owner who runs T3 some other way keeps it (the socket
    couldn't bind now and would take the port from it at the next restart)."""
    if (not is_t3_owner() or os.path.exists(T3_MANAGED_MARK) or os.path.exists(T3_RETIRED_MARK)
            or t3_old_installed() or not shutil.which("t3")):
        return False
    if t3_runtime_info() or any(sb.tcp_listening(p) for p in owner_t3_ports()):
        return False
    os.makedirs(os.path.dirname(T3_MANAGED_MARK), exist_ok=True)
    open(T3_MANAGED_MARK, "a").close()
    return True


def t3_old_installed():
    return os.path.exists(os.path.join(UNIT_DIR, T3_OLD))


T3_AGENTS_SLICE = "app-t3code.slice"
T3_AGENTS_WEIGHT = 100


def t3_versions(a):
    """Every account's T3 on this machine, from the janitor's last tick (/var/lib/sharedbox/t3.json)."""
    st = sb.read_json(sb.T3_STATE, {}) or {}
    data = {"target": st.get("target") or sb.t3_box_version(), "channel": sb.t3_channel(CFG),
            "checked": st.get("ts") or 0, "accounts": st.get("accounts") or {}}
    if getattr(a, "json", False):
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    print(f"T3 on this machine: {data['target'] or '?'} ({data['channel']} channel); checked "
          + (fmt_ts(data["checked"]) if data["checked"] else "never (the janitor tick hasn't run yet)"))
    for name, r in sorted(data["accounts"].items()):
        state = {"running": "running", "asleep": "asleep, wakes when opened", "off": "off", "legacy":
                 "running as T3's own t3code.service"}.get(r.get("state"), r.get("state") or "?")
        ver = r.get("version") or "-"
        note = "" if not r.get("version") or ver == data["target"] else \
            "  (moves to the machine's version when idle)"
        print(f"  {name:<16}{ver:<32}{state}{note}")


def portal_t3(pair, app=False, label=None, ttl="30m"):
    if not shutil.which("t3"):
        return {"ok": False, "error": "T3 isn't installed on this machine yet. Ask the owner."}
    r, host = t3_ports(), sb.tailscale_ip4()
    if not r or not host:
        return {"ok": False, "error": "Tailscale isn't running on the machine. Ask the owner."}
    host, port, env = t3_env()
    t3_ensure(host, port, env, quiet=True)
    if not pair:
        return {"ok": True}
    deadline = time.time() + 150  # the very first start downloads T3
    while not t3_up(host, env):
        if time.time() > deadline:
            return {"ok": False, "starting": True,
                    "error": "T3 is still starting (the first start downloads it). Try again in a minute."}
        time.sleep(2)
    time.sleep(2)
    env = t3_live_env(host, env)
    t3_starter(env)
    label = label or (f"{ME.pw_name} T3 app" if app else f"{ME.pw_name} (join page)")  # the label spots the app later
    url, why = t3_pair_run(host, env, ttl, label, dict(user_env(), **env))
    if not url:
        return {"ok": False, "error": why or "pairing failed; try again, or ask the owner to check `box t3 logs`"}
    url = public_t3_url(url, host, port)
    out = {"ok": True, "pair_url": url, "app_link": sbconnect.t3_app_link(url), "url": f"http://{host}:{port}/"}
    if app:  # for the setup prompt: the apps already connected (the laptop agent can't read the app's settings)
        out["apps"] = t3_app_sessions()
    return out


def app_setup_prompt(url):
    """The setup prompt for the agent on the friend's laptop, with what the machine knows (their Tailscale account,
    T3 apps already connected): the same text as the dashboard's "Make a setup prompt"."""
    rec = (sb.registry().get("users") or {}).get(ME.pw_name) or {}
    ts = sbconnect.ts_facts(sb.tailscale_status(), rec)
    return sbconnect.app_prompt(url, portal_url(), socket.gethostname(), ts_login=ts["login"], ts_mode=ts["mode"],
                                apps=t3_app_sessions(), expires=sbconnect.pair_expires(time.time()))



def my_ts_identity():
    """What the machines need to recognize this person's Tailscale account (users.json record: email, ts_id, login)."""
    rec = (sb.registry().get("users") or {}).get(ME.pw_name) or {}
    return {k: str(rec.get(k) or "") for k in ("email", "ts_id", "login")}


PHONE_HOURS = 24  # a phone code's life: the person installs two apps and signs in first, maybe later that day


def phone_hours(v):
    """A phone code's life in hours: 1 to PHONE_HOURS, else PHONE_HOURS."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= PHONE_HOURS else PHONE_HOURS


def t3_app_here(ident=None, phone=0):
    """This machine's part of the all-machines setup prompt: a one-time pairing link for the T3 app (portal_t3) plus
    what this machine's own Tailscale says about the person's account. `ident` comes from the machine that asked
    (their home machine knows their email and Tailscale id; a copy of the account here may not). phone: a code for
    `box t3 phone` that works that many hours, with its own label (it isn't the laptop's app: t3_app_sessions)."""
    if phone:
        out = dict(portal_t3(True, label=f"{ME.pw_name}'s phone", ttl=f"{phone}h"), hours=phone)
    else:
        out = portal_t3(True, app=True)
    rec = {k: v for k, v in (ident or {}).items() if v} or my_ts_identity()
    ts = sbconnect.ts_facts(sb.tailscale_status(), rec)
    import sbfed
    out.update(box=sbfed.self_name(sb.boxes(CFG), sb.tailscale_ip4(), socket.gethostname()),
               ts_login=ts["login"], ts_mode=ts["mode"])
    return out


FLEET_PEER_TIMEOUT = 240  # the first T3 start on a machine downloads T3 (~1-2 min)


def t3_phone(a):
    """`box t3 phone [--on MACHINE]`: the address and a one-time code of this person's own T3 for the T3 app on their
    phone, with the steps to pass on. Without --on it's their home machine: an agent may run on any machine with
    room, but the person's threads are at home."""
    rec = (sb.registry().get("users") or {}).get(ME.pw_name) or {}
    here, peers = me_box(), projects_peers()
    want = (getattr(a, "on", None) or "").strip().lower()
    if want and want != here and want not in peers:
        sys.exit(f"box t3 phone: {sb.printable(want)} isn't one of your machines ({', '.join([here, *sorted(peers)])})")
    home = rec.get("home_box")
    box = want or (home if home in peers else here)
    status, ident = sb.tailscale_status() or {}, my_ts_identity()
    hours = phone_hours(getattr(a, "hours", None))
    if box == here:
        m = t3_app_here(ident, phone=hours)
        m["box"] = here
    else:
        m = fleet_peer_link(box, peers[box], dict(ident, phone=hours))
    if not m.get("pair_url"):
        sys.exit(f"box t3 phone: no code from {box}: {m.get('error') or 'no answer'}")
    login, mode = m.get("ts_login") or "", m.get("ts_mode") or ""
    if is_t3_owner() and not login:  # no friend record: the machine is on the owner account's own tailnet
        me = (status.get("Self") or {}).get("UserID")
        login, mode = str(((status.get("User") or {}).get(str(me)) or {}).get("LoginName") or ""), "member"
        login = login if "@" in login else ""  # a tagged machine has no person's account
    lasts = f"{m['hours']} hour{'s' * (m['hours'] != 1)}" if m.get("hours") else "30 minutes"  # an older treehouse there: its usual link
    others = [n for n in sorted([here, *peers]) if n != box]
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "box": box, "address": sbconnect.app_origin(m["pair_url"]),
                          "code": sbconnect.pair_code(m["pair_url"]), "lasts": lasts, "ts_login": login,
                          "email": ident["email"], "ts_mode": mode, "other_machines": others}, indent=2))
        return
    print(sbconnect.phone_text(dict(m, ts_mode=mode), others, ts_login=login, email=ident["email"], lasts=lasts))


def fleet_peer_link(name, dest, ident):
    """One other machine's answer for t3_app_fleet, over the federation's SSH as this person. Falls back to the
    older `box _portal t3-pair app` on machines that don't have `t3-app-here` yet (no Tailscale facts then)."""
    row = {"box": name}
    try:
        r = fed_ssh(dest, "box _portal t3-app-here", json.dumps(ident), timeout=FLEET_PEER_TIMEOUT)
        if '"unknown action"' in r.stdout:  # an older treehouse there
            r = fed_ssh(dest, "box _portal t3-pair app", timeout=FLEET_PEER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return dict(row, error=f"{name} took too long to answer. Try again in a few minutes")
    except OSError as ex:
        return dict(row, error=str(ex)[:120])
    if r.returncode == 255:
        err = r.stderr.strip().splitlines()[-1:] or [""]
        why = ("your account there isn't connected to this machine yet (machines connect by themselves within a few "
               "minutes)" if "Permission denied" in err[0] else f"{name} is offline or not reachable from this machine")
        return dict(row, error=why)
    try:
        ans = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        return dict(row, error=f"{name} gave no answer")
    if not isinstance(ans, dict):
        return dict(row, error=f"{name} gave no answer")
    if not ans.get("ok") or not sbconnect.app_origin(ans.get("pair_url")):
        return dict(row, error=str(ans.get("error") or "no pairing link")[:200])
    row.update(pair_url=ans["pair_url"], ts_login=str(ans.get("ts_login") or ""), ts_mode=str(ans.get("ts_mode") or ""),
               apps=[a for a in ans.get("apps") or () if isinstance(a, dict)])
    if isinstance(ans.get("hours"), int):
        row["hours"] = ans["hours"]
    return row


def t3_app_fleet():
    """Pairing links for the T3 app from EVERY treehouse machine (BOXES) this account can reach: this one directly,
    the others in parallel over the federation's SSH (`box _portal t3-app-here` there, as this person). Machines
    without a link say why. {"ok", "machines": [{box, pair_url, app_link, ts_login, ts_mode, apps, error}],
    "ts_login", "expires"}. ok = at least one link."""
    from concurrent.futures import ThreadPoolExecutor
    ident = my_ts_identity()
    peers = projects_peers()
    with ThreadPoolExecutor(max_workers=max(1, len(peers))) as pool:
        futs = {n: pool.submit(fleet_peer_link, n, d, ident) for n, d in sorted(peers.items())}
        here = t3_app_here(ident)
        rows = [{"box": here.get("box") or socket.gethostname(), "pair_url": here.get("pair_url") or "",
                 "ts_login": here.get("ts_login", ""), "ts_mode": here.get("ts_mode", ""),
                 "apps": here.get("apps") or [], "error": "" if here.get("ok") else str(here.get("error") or "")}]
        rows += [f.result() for f in futs.values()]
    for m in rows:
        m["app_link"] = sbconnect.t3_app_link(m.get("pair_url") or "")
    login = next((m["ts_login"] for m in rows if m.get("ts_login")), "")
    return {"ok": any(m.get("pair_url") for m in rows), "machines": rows, "ts_login": login,
            "expires": sbconnect.pair_expires(time.time())}


def fleet_setup_prompt(res):
    return sbconnect.fleet_prompt(res.get("machines") or [], portal_url(), ts_login=res.get("ts_login", ""),
                                  expires=res.get("expires", ""))


def t3_starter(env):
    """First time only: a ready-made project, so T3 opens straight into something to chat in."""
    marker = os.path.join(HOME, ".sharedbox", "t3-starter")
    if os.path.exists(marker):
        return
    d = os.path.join(HOME, "my-first-app")
    os.makedirs(d, exist_ok=True)
    if not os.path.exists(os.path.join(d, ".git")):
        subprocess.run(["git", "init", "-q", "-b", "main", d], capture_output=True)
        with open(os.path.join(d, "README.md"), "w") as f:
            f.write("# My first app\n\nAsk your agent to build something here, e.g. "
                    "\"make me a simple website about my favourite movies and give me the link\".\n")
    r = subprocess.run(["t3", "project", "add", d, "--title", "My first app"],
                       env=dict(user_env(), **env), capture_output=True, text=True, timeout=60)
    if r.returncode == 0:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        open(marker, "w").close()


def t3_error_line(text):
    """The message in a failed t3 command's output, without its stack trace (fed-status shows it)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    msg = [ln for ln in lines if ln != "ERROR" and not ln.startswith("at ") and "file://" not in ln]
    return sb.printable(msg[0] if msg else (lines[-1] if lines else "no output"))[:150]
