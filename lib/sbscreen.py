"""`box screen`: a private screen for desktop programs (Electron, Tauri, GTK, a real browser window) on a machine without a
display, which an agent can look at and use, and a person can watch and take over in a web page.

This is the command; the screen itself is one background program (lib/sbscreenhost.py) in the same control group as the agent
that asked for it, and it ends with that agent. Each agent session has its own screen (--name for more than one), and
commands act on that one: `box screen ls` shows the account's others.
Stdlib only.
"""

import fcntl
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time

import sbagents

PARTS = {"Xvnc": "tigervnc", "jwm": "jwm"}      # program -> the package it is in
PICTURES_DAYS = 3
SIZE = "1280x800"
PAUSED = 3                                      # exit code: a person has the screen


def base():
    return f"/run/user/{os.getuid()}/treehouse-screens"


def files(home):
    return os.path.join(home, ".cache", "treehouse", "screens")


def fail(a, text, code=1, **more):
    if a.json:
        print(json.dumps({"error": text, **more}))
    else:
        print(f"box screen: {text}", file=sys.stderr)
    sys.exit(code)


# ---------- whose screen ----------

def _stat(pid):
    """(parent, start) of a process, or None."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read()
        p = st[st.rindex(")") + 2:].split()
        return int(p[1]), int(p[19])
    except (OSError, ValueError, IndexError):
        return None


def _group(pid):
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            return f.read()
    except OSError:
        return None


def owner(pid=None, read=sbagents.read_proc, stat=_stat, group=_group):
    """[pid, start] of what the screen belongs to and ends with: the nearest coding agent above this command, else the
    outermost program in its control group (the shell of a terminal or an SSH login)."""
    pid = pid or os.getpid()
    here, top = group(pid), None
    st = stat(pid)
    while st and st[0] > 1:
        pid = st[0]
        st = stat(pid)
        p = read(pid)
        if not st or not p or group(pid) != here:
            break
        top = [pid, st[1]]
        if sbagents.which(*p):
            break
    return top


def screens():
    """Every running screen of this account; folders of ones that were killed are cleared away."""
    out = []
    try:
        names = sorted(os.listdir(base()))
    except OSError:
        return out
    for n in names:
        d = os.path.join(base(), n)
        try:
            with open(os.path.join(d, "info.json")) as f:
                i = json.load(f)
        except (OSError, ValueError):
            continue            # starting right now, or not ours to judge
        if (_stat(i["pid"]) or (0, 0))[1] == i["start"]:
            out.append(dict(i, dir=d))
        else:
            shutil.rmtree(d, ignore_errors=True)
            if re.fullmatch(r"[0-9a-f]{8}", os.path.basename(i["files"])):
                shutil.rmtree(i["files"], ignore_errors=True)
    return out


def pick(a, mine):
    """The screen a command is about, or None."""
    all_ = screens()
    want = a.screen or os.environ.get("TREEHOUSE_SCREEN")
    if want:
        own = [s for s in all_ if s["owner"] == mine and s["name"] == want]
        return next(iter(own or [s for s in all_ if s["id"] == want]), None)
    own = [s for s in all_ if s["owner"] == mine]
    if len(own) > 1:
        named = [s for s in own if s["name"] == "main"]
        if not named:
            fail(a, "this session has several screens: add --screen " + " or ".join(s["name"] for s in own))
        return named[0]
    return own[0] if own else None


def ask(screen, op, timeout=30, **q):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(os.path.join(screen["dir"], "ctl.sock"))
        s.sendall(json.dumps(dict(q, op=op)).encode() + b"\n")
        out = b""
        while d := s.recv(1 << 16):
            out += d
        return json.loads(out)
    except socket.timeout:
        return {"error": "the screen didn't answer in time"}
    except (OSError, ValueError):
        return {"error": "the screen has closed: start it again with box screen run"}
    finally:
        s.close()


def need(a):
    s = pick(a, owner())
    if not s:
        others = [x for x in screens()]
        fail(a, (f"there's no screen called {a.screen} here" if a.screen else "this session has no screen yet") +
             ": start one with box screen run -- PROGRAM" + (" (the account's others: box screen ls)" if others else ""))
    return s


# ---------- starting ----------

def start(a, home):
    missing = [pkg for prog, pkg in PARTS.items() if not shutil.which(prog)]
    if missing:
        fail(a, "the programs for a private screen aren't on this machine. Install them for this account, then try again: "
                f"box install {' '.join(missing)}", missing=missing)
    m = re.fullmatch(r"([0-9]{3,4})x([0-9]{3,4})", a.size)
    if not m or not (320 <= int(m[1]) <= 4096 and 240 <= int(m[2]) <= 4096):
        fail(a, f"{a.size!r} isn't a size: write it like {SIZE}")
    if not os.path.isdir(f"/run/user/{os.getuid()}"):
        fail(a, "this session has no folder of its own under /run/user, so a screen couldn't be kept private. Run it from an "
                "agent session, T3 or an SSH login")
    os.makedirs(base(), mode=0o700, exist_ok=True)
    mine = owner()
    with open(os.path.join(base(), ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)        # two commands at once don't start two
        name = a.screen or "main"
        had = next((s for s in screens() if s["owner"] == mine and s["name"] == name), None)
        if had:
            return had, False
        id_ = secrets.token_hex(4)
        d, keep = os.path.join(base(), id_), os.path.join(files(home), id_)
        os.mkdir(d, 0o700)
        os.makedirs(keep, mode=0o700)
        prune(home)
        settings = {"id": id_, "name": name, "dir": d, "files": keep, "size": [int(m[1]), int(m[2])], "owner": mine,
                    "xvnc": shutil.which("Xvnc"), "jwm": shutil.which("jwm"), "dbus": shutil.which("dbus-daemon")}
        r, w = os.pipe()
        with open(os.path.join(keep, "host.log"), "wb") as log:
            p = subprocess.Popen([sys.executable, "-I", os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                                                    "sbscreenhost.py"), str(w)],
                                 stdin=subprocess.PIPE, stdout=log, stderr=log, pass_fds=(w,), start_new_session=True, cwd="/")
        os.close(w)
        p.stdin.write(json.dumps(settings).encode())
        p.stdin.close()
        with os.fdopen(r) as f:
            said = f.readline()
        try:
            res = json.loads(said)
        except ValueError:
            with open(os.path.join(keep, "host.log"), errors="replace") as f:
                res = {"error": "the screen didn't start: " + (f.read().strip().splitlines() or ["no reason given"])[-1][:300]}
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(keep, ignore_errors=True)
        if res.get("error"):
            fail(a, "the screen didn't start: " + res["error"].removeprefix("the screen didn't start: "))
        return next(s for s in screens() if s["id"] == id_), True


def prune(home):
    """Pictures are for the chat they were taken in: old ones go."""
    d = os.path.join(files(home), "pictures")
    os.makedirs(d, mode=0o700, exist_ok=True)
    for e in os.scandir(d):
        if e.is_file(follow_symlinks=False) and time.time() - e.stat(follow_symlinks=False).st_mtime > PICTURES_DAYS * 86400:
            os.unlink(e.path)


# ---------- answers ----------

def window_line(w):
    return (f"{w['id']}  {w['w']}x{w['h']} at {w['x']},{w['y']}  {w['app']}: {w['title'] or '(no title)'}"
            + ("  [active]" if w["active"] else ""))


def shot_text(r):
    out = f"{r['path']}  ({r['size'][0]}x{r['size'][1]}, {r['taken']})"
    if r["at"] != [0, 0]:
        out += f"\nIts top left is {r['at'][0]},{r['at'][1]} on the screen: add that to a position in it before you click."
    if r["changed"] is False:
        out += "\nNothing on the screen has changed since the last picture: what you did last had no visible effect (yet)."
    if r["changed"] == "pointer":
        out += "\nOnly the spot around the mouse pointer has changed since the last picture."
    if not r["settled"]:
        out += "\nThe screen was still moving, so this may be halfway. Take another one, or wait longer: --wait 5"
    return out


def run_text(r, cmd):
    if r["started"]:
        return (f"{cmd} is open" + (", but its window is still empty" if r["empty"] else "") + ":\n"
                + "\n".join("  " + window_line(w) for w in r["windows"]))
    now = "\nWindows on the screen now:\n" + "\n".join("  " + window_line(w) for w in r["windows"]) if r["windows"] else ""
    if r["exited"]:
        return f"{cmd} ended with an error (code {r['exited']}) before it showed a window.\n{r['output']}".rstrip() + now
    if r["exited"] == 0:
        return (f"{cmd} ended and opened no new window. If it was already open, that copy may have taken it: on this screen "
                "(look: box screen shot) or, for some programs, in another session of this account (--own-settings starts a "
                "separate copy)." + now)
    return f"{cmd} runs, but it hasn't shown a window yet. What it says: {r['log']}" + now


def cli(a, sb, cfg, home):
    """Every `box screen` command."""
    def done(r, text):
        if r.get("error"):
            more = {k: v for k, v in r.items() if k != "error"}
            fail(a, r["error"], PAUSED if r.get("paused") else 1, **more)
        print(json.dumps(r) if a.json else text(r) if callable(text) else text)

    if a.op == "ls":
        mine = owner()
        rows = [dict(ask(s, "status"), own=s["owner"] == mine) for s in screens()]
        rows = [r for r in rows if not r.get("error")]
        return done({"screens": rows}, "\n".join(
            f"{r['id']}  {r['name']}  {r['size'][0]}x{r['size'][1]}  {r['memory_mb']} MB  {len(r['windows'])} windows"
            + ("  [this session's]" if r["own"] else "") + ("  [a person has it]" if r["control"] == "person" else "")
            for r in rows) or "No private screens are open for this account.")
    if a.op == "run":
        cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
        if not cmd:
            fail(a, "which program? box screen run -- PROGRAM ARGUMENTS")
        s, _ = start(a, home)
        mask = os.umask(0)
        os.umask(mask)
        r = ask(s, "run", a.wait + 30, cmd=cmd, cwd=os.getcwd(), env=dict(os.environ), umask=mask, wait=a.wait,
                own_settings=a.own_settings)
        if not r.get("error"):
            r = dict(r, screen=s["id"], name=s["name"])
        done(r, lambda r: run_text(r, os.path.basename(cmd[0])))
        sys.exit(0 if r["started"] or r["exited"] == 0 else 1)
    s = need(a)
    if a.op == "stop":
        r = ask(s, "stop")
        for _ in range(100):
            if (_stat(s["pid"]) or (0, 0))[1] != s["start"]:
                break
            time.sleep(0.05)
        return done(r, "The screen and everything on it is closed.")
    if a.op == "status":
        return done(ask(s, "status"), lambda r: f"{r['name']} ({r['id']}): {r['size'][0]}x{r['size'][1]}, {r['memory_mb']} MB, "
                    + ("a person has it" if r["control"] == "person" else "yours")
                    + (f", {r['watching']} watching" if r["watching"] else "")
                    + "".join("\n  " + window_line(w) for w in r["windows"]))
    if a.op == "env":
        r = ask(s, "env")
        import shlex
        return done(r, lambda r: "\n".join(f"export {k}={shlex.quote(v)}" for k, v in r["env"].items()))
    if a.op == "shot":
        return done(shot(a, s, home), shot_text)
    if a.op == "windows":
        r = ask(s, "windows", focus=a.focus, close=a.close, fill=a.fill)
        return done(r, lambda r: "\n".join(map(window_line, r["windows"])) or "No windows are open on this screen.")
    if a.op == "wait":
        r = ask(s, "wait", a.seconds + 10, seconds=a.seconds)
        if r.get("control") == "person":
            fail(a, "the person still has the screen. Run box screen wait again, or go on with something else", PAUSED,
                 control="person")
        return done(r, "The screen is yours again. Look before you go on: box screen shot" if r.get("waited") else
                    "Nobody has taken over: the screen is yours.")
    if a.op == "view":
        return view(a, s, sb, cfg, done)
    q = {"click": lambda: dict(x=a.x, y=a.y, button=a.button, times=2 if a.double else 1, hold=a.hold or []),
         "move": lambda: dict(x=a.x, y=a.y), "scroll": lambda: dict(x=a.x, y=a.y, steps=a.steps),
         "drag": lambda: {"from": [a.x, a.y], "to": [a.to_x, a.to_y]},
         "type": lambda: dict(text=sys.stdin.read() if a.text == "-" else a.text), "key": lambda: dict(keys=a.keys)}[a.op]()
    long = len(q.get("text", "")) * 0.02
    r = ask(s, a.op, 30 + long, **q)
    if a.shot and not r.get("error"):
        r = dict(r, shot=shot(a, s, home))
        if r["shot"].get("error"):
            fail(a, r["shot"]["error"])
    done(r, lambda r: shot_text(r["shot"]) if a.shot else "Done. See what it did: box screen shot")


def shot(a, s, home):
    folder = os.path.join(files(home), "pictures")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = getattr(a, "path", None)
    region = None
    if getattr(a, "region", None):
        m = re.fullmatch(r"(-?\d+),(-?\d+),(\d+),(\d+)", a.region)
        if not m:
            fail(a, "--region takes X,Y,WIDTH,HEIGHT, like 0,0,640,400")
        region = [int(v) for v in m.groups()]
    wait = getattr(a, "wait", None) or 2.5
    return ask(s, "shot", wait + 30, path=os.path.abspath(path) if path else None, folder=folder, region=region,
               window=getattr(a, "window", None), longest=wait)


def view(a, s, sb, cfg, done):
    """A link to watch the screen and take it over. In T3 the agent opens it in T3's own browser, which T3 shows on every
    device, so nothing new is reachable from anywhere. Without T3: the account's own link."""
    uid, ports, address = os.getuid(), None, None
    friend = sb.cfg_int(cfg, "FRIEND_UID_MIN") <= uid <= sb.cfg_int(cfg, "FRIEND_UID_MAX")
    if friend:
        lo, hi = sb.port_range(cfg, uid)
        ports = list(range(hi - 1, lo, -1))     # the first and last are T3's
    in_t3 = bool(os.environ.get("T3CODE_THREAD_ID"))
    public = sb.public_url(cfg) if friend else ""
    if (a.device or not in_t3) and not public:
        address = sb.tailscale_ip4()            # without Tailscale there's no such link; the screen itself doesn't need it
    r = ask(s, "view", address=address, ports=ports)
    if r.get("error"):
        return done(r, "")
    key, port = r.pop("key"), r.pop("port")
    if in_t3 and not a.device:
        r.update(url=f"http://127.0.0.1:{port}/#k={key}", where="t3")
    elif public and lo < port < hi:
        r.update(url=f"{public}/p/{port}/#k={key}", where="device")
    elif address:
        r.update(url=f"http://{address}:{port}/#k={key}", where="device")
    else:
        r.update(url=f"http://127.0.0.1:{port}/#k={key}", where="machine")
    how = {"t3": "Open it with preview_open (T3's browser), then tell the person: in the browser tab beside the chat, press Take "
                 "control, then Take over on the page; Give back when done.",
           "device": "Give the person this link. They press Take over on the page to use the screen, and Give back when done.",
           "machine": "Only a browser on this machine can open it: Tailscale isn't connected, and this account has no public "
                      "link."}[r["where"]]
    r["how"] = how
    done(r, f"{r['url']}\nWorks once, for {r['expires_in'] // 60} minutes. {how}\nThen: box screen wait")


def add_parsers(s, sb, cfg, home):
    import argparse
    x = s.add_parser("screen", help="a private screen for desktop programs: run -- CMD, shot, click, type, key, drag, windows, "
                                    "view (a person watches and takes over), stop (box help screen)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true")
    common.add_argument("--screen", "--name", metavar="NAME", help="which screen, when this session has more than one")
    after = argparse.ArgumentParser(add_help=False)
    after.add_argument("--shot", action="store_true", help="then take a picture, once the screen stands still")
    ops = x.add_subparsers(dest="op", required=True, metavar="<command>")

    def op(name, text, *parents):
        p = ops.add_parser(name, help=text, parents=[common, *parents])
        p.set_defaults(fn=lambda a: cli(a, sb, cfg, home))
        return p
    p = op("run", "start a program on the screen (opens the screen first) and wait for its window")
    p.add_argument("--size", default=SIZE, help=f"of a new screen (default {SIZE})")
    p.add_argument("--wait", type=float, default=30, help="seconds to wait for a window (default 30)")
    p.add_argument("--own-settings", action="store_true", help="with empty settings of its own, not this account's")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    p = op("shot", "a picture of the screen, once it stands still")
    p.add_argument("path", nargs="?", help="where to save it (default: a new file)")
    p.add_argument("--window", metavar="ID", help="only this window"); p.add_argument("--region", metavar="X,Y,W,H")
    p.add_argument("--wait", type=float, help="how long to wait at most for the screen to stand still (default 2.5 seconds)")
    for name, text in (("click", "press a mouse button"), ("move", "move the mouse, for menus and tips that open by themselves"),
                       ("scroll", "turn the mouse wheel: steps down, or up when negative"),
                       ("drag", "drag from one place to another")):
        p = op(name, text, after)
        p.add_argument("x", type=int); p.add_argument("y", type=int)
        if name == "click":
            p.add_argument("--button", choices=["left", "right", "middle"], default="left")
            p.add_argument("--double", action="store_true")
            p.add_argument("--hold", action="append", choices=["ctrl", "shift", "alt", "super"])
        if name == "scroll":
            p.add_argument("steps", type=int)
        if name == "drag":
            p.add_argument("to_x", type=int); p.add_argument("to_y", type=int)
    p = op("type", "type text, line breaks included; - reads it from stdin", after)
    p.add_argument("text")
    p = op("key", "press keys: Return, F5, ctrl+shift+t", after)
    p.add_argument("keys", nargs="+")
    p = op("windows", "the windows on the screen")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--focus", metavar="ID"); g.add_argument("--close", metavar="ID"); g.add_argument("--fill", metavar="ID", help="as large as the screen")
    p = op("view", "a link to watch the screen and take it over")
    p.add_argument("--device", action="store_true", help="for the person's own browser instead of T3's")
    p = op("wait", "wait until the person gives the screen back")
    p.add_argument("seconds", type=float, nargs="?", default=100)
    op("status", "this session's screen: who has it, its windows, its memory")
    op("env", "the variables a program needs to show on it (for your own test runner)")
    op("ls", "every private screen of this account")
    op("stop", "close the screen and everything on it")
