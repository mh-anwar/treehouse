"""Whose work an install or a restart of this machine would disturb right now (root: the nightly update and restarts).

An update by itself restarts services (Tailscale for a moment, too), a restart everything. Neither happens while there is
work of an agent here, or work that depends on this machine from another one:
  - an agent process that uses the processor, with everything it started (sbcommon.busy_agents), or waits for a command
    it started, also one that uses no processor here (a sleep, a test in a container, one on another machine);
  - a T3 on this machine with a running turn, tool or subagent, also one that runs on another machine (`box _busy`, asked
    as each account: the database is theirs);
  - a linked machine that runs something here (a moved check, a Nix build) or moves data over a connection with this one
    (a browser it controls here, a copy).
What can't be asked counts as busy. A leftover can therefore block for long; the reasons name it, and they are what the
owner is told (sbrecovery.note_wait)."""
import json
import os
import pwd
import re
import subprocess
import sys
import time

import sbcommon as sb

MOVED_BYTES = 8 << 10      # in one sample, over one connection: more than keep-alives and status questions
SAMPLE_S = 5
LATE_S = 60                # a program an agent started this long after itself isn't one of its helpers (commands())


def account(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def agents(uids, found=None):
    """["ada: claude running node", ...]. found() is called as soon as it is clear that there are any: naming what they
    run takes seconds for each."""
    busy = sb.busy_agents(set(uids), seconds=SAMPLE_S)
    if busy and found:
        found()
    out = {f"{account(uid)}: {agent}" + (f" running {p}" if p and p != agent else "")
           for pid, (uid, agent) in busy.items() for p in [sb.busiest_program(pid)]}
    if not out:
        procs, running = sb.process_table(), sb.agent_processes(set(uids))
        for pid, v in running.items():
            waits = {remote_command(sb.argv_of(p)) if procs[p][1] == "ssh" else "rsync"
                     for p in sb.tree_of(pid, procs) if procs[p][1] in ("ssh", "rsync")} or \
                    {sb.program_of(p, procs) for p in commands(pid, procs, running)}
            if waits:
                out.add(f"{account(v[0])}: {v[1]} (process {pid}, started {ago(sb.session_age(pid)[1])} ago) waiting for "
                        + ", ".join(sorted(waits)[:3]))
        if out and found:
            found()
    return sorted(out)


def commands(agent, procs, running):
    """The commands an agent process waits for, among what it started itself. Claude Code and Codex start each one in a
    session of its own (setsid), a single quiet one too, which has no shell left to see: `bash -lc "sleep 60"` becomes
    the sleep. What they keep while idle stays in their session: MCP servers (also ones behind `bash -c`), T3's helper
    shell, Codex's code-mode host. An agent that doesn't do that: what it started well after itself counts, as MCP
    servers start with it; one that was started again later counts too, better that than missing work."""
    age, out = sb.session_age(agent)[1], []
    for p, v in procs.items():
        if v[0] == agent:
            session, its = sb.session_age(p)
            if session == p or (session and age - its > LATE_S and p not in running):
                out.append(p)
    return out


def ago(s):
    return f"{max(1, int(s // 60))} min" if s < 7200 else f"{int(s // 3600)} h" if s < 172800 else f"{int(s // 86400)} days"


def remote_command(argv):
    """"pytest on birchbox" from an ssh command line: the program's name only, never its arguments."""
    args = argv[1:]
    while args and args[0].startswith("-"):
        # an option with its value as the next word (-p 22), or in the same one (-p22)
        args = args[2 if len(args[0]) == 2 and args[0][1] in "BbcDEeFIiJLlmOoPpQRSWw" else 1:]
    host = args[0].rsplit("@", 1)[-1] if args else ""
    host = host if re.fullmatch(r"[A-Za-z0-9._-]{1,60}", host) else "another machine"
    for part in re.split(r"&&|\|\||[;|\n]", " ".join(args[1:])):
        words = [w for w in part.split() if not re.match(r"-|\w+=|\d+[smh]?$", w)]
        while words and words[0] in ("sudo", "env", "exec", "nohup", "nice", "timeout"):
            words.pop(0)
        name = os.path.basename(words[0]) if words else ""
        if name in ("for", "while", "until", "if", "case"):
            break
        if name not in ("", "cd", "set", "export", "source", ".") and re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", name):
            return f"{name} on {host}"
    return f"a command on {host}"


def t3(uids):
    """Work each account's T3 knows of, asked as that account."""
    out = []
    for uid in sorted(uids):
        try:
            pw = pwd.getpwuid(uid)
        except KeyError:
            continue
        env = {"HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name, "PATH": "/usr/local/bin:/usr/bin:/bin",
               "SHAREDBOX_LIB": sb.LIB_DIR, "SHAREDBOX_CONF": sb.CONF_PATH, "SHAREDBOX_STATE": sb.STATE_DIR}
        try:
            r = subprocess.run(["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups", "--",
                                sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_busy"], env=env, cwd="/",
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            why = json.loads(r.stdout[:65536]) if r.returncode == 0 else ["couldn't ask its T3"]
        except (OSError, ValueError, subprocess.SubprocessError):
            why = ["couldn't ask its T3"]
        out += [f"{pw.pw_name}: {sb.printable(str(x))[:120]}" for x in (why if isinstance(why, list) else [])[:3]]
    return out


def connections(text):
    """{(local, peer): (bytes moved so far, [pids])} from `ss -tnpiH state established`."""
    out, key = {}, None
    for line in text.splitlines():
        if line[:1].isspace():
            if key:
                out[key] = (sum(int(n) for n in re.findall(r"\bbytes_(?:sent|received):(\d+)", line)), out[key][1])
            continue
        f = line.split()
        key = tuple(re.sub(r"^\[(?:::ffff:)?([^\]]*)\]", r"\1", x) for x in f[2:4]) if len(f) >= 4 else None
        if key:
            out[key] = (0, [int(p) for p in re.findall(r"pid=(\d+)", line)])
    return out


def ss():
    r = subprocess.run(["ss", "-tnpiH", "state", "established"], capture_output=True, text=True, timeout=30)
    return connections(r.stdout)


def machines(cfg):
    """Work linked machines have here."""
    names = {ip: n for n, ip in sb.boxes(cfg).items() if ip != sb.tailscale_ip4()}
    if not names:
        return []
    web = str(cfg.get("WEB_PORT") or "8090")
    first = ss()
    ran = {k: ssh_command(pids) for k, (_, pids) in first.items() if k[0].endswith(":22")}
    time.sleep(SAMPLE_S)
    out, procs = set(), sb.process_table()
    for key, (moved, pids) in ss().items():
        name, port = names.get(key[1].rsplit(":", 1)[0]), key[0].rsplit(":", 1)[1]
        if not name or key not in first:
            continue                                # a question of a moment
        cmd = ssh_command(pids) if port == "22" else None
        if cmd and cmd == ran.get(key):
            out.add(f"{name} runs {cmd[1]} here")
        elif moved - first[key][0] > MOVED_BYTES and web not in (port, key[1].rsplit(":", 1)[1]):
            prog = next((procs[p][1] for p in pids if p in procs), "")
            prog = "an SSH tunnel or file copy" if prog.startswith("sshd") else sb.printable(prog)[:40] or "a program"
            out.add(f"{name} moves data with {prog} here")
    return sorted(out)


def ssh_command(pids):
    """(pid, name) of what an SSH connection runs here, None for one that only waits: a kept connection, or a window with
    nothing but its prompt (sshd starts a login shell as "-bash", a command as "bash -c")."""
    procs = sb.process_table()
    # sshd's two processes for a connection both hold it, one below the other: each program once
    below = {p for r in pids for p in sb.tree_of(r, procs) if not procs[p][1].startswith("sshd")}
    if len(below) == 1:
        p = min(below)
        if procs[p][1] in sb.SHELLS and sb.argv_of(p)[:1] == ["-" + procs[p][1]]:
            return None
    return (min(below), procs[max(below)][1]) if below else None


def reasons(cfg, uids=None, found=None):
    """[why not now], [] when an install or a restart disturbs nobody. The cheap questions first; found: see agents()."""
    if uids is None:
        uids = {uid for uid, _ in sb.limited_accounts(cfg).values()}
    out = agents(uids, found) if uids else []
    if out or os.geteuid() != 0:
        return out
    try:
        return t3(uids) + machines(cfg)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return [f"couldn't tell what runs here ({type(e).__name__})"]


def wait_quiet(cfg, seconds, uids=None, samples=3, every=20):
    """Until nothing would be disturbed, for `samples` looks in a row (an agent between two steps looks idle for a
    moment): [], or the last reasons after `seconds`."""
    end, quiet, why = time.time() + seconds, 0, []
    while True:
        now = reasons(cfg, uids)
        quiet, why = (0, now) if now else (quiet + 1, why)
        if quiet >= samples:
            return []
        if time.time() >= end:
            return why or ["agents start again and again"]
        time.sleep(every)
