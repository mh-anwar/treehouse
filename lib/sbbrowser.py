"""A test browser on another machine, while the app, the database and the test runner stay where the agent is
(docs/multibox.md, "Browsers that move").

Playwright starts Chromium as a child process and talks to it over two pipes (`--remote-debugging-pipe`, file descriptors
3 and 4). The hook (browser-hook.cjs) puts `sharedbox-browser` in the browser's place. That starts the same
browser on a machine with room and carries everything over one ssh connection:
- the two debugging pipes, so there is no debugging port on any machine, for anyone;
- the browser's network. It runs with none of its own (a network namespace with only loopback), behind a SOCKS proxy that
  opens every connection on the agent's machine. So `localhost:3000` is the agent's own app, on any port, with the same
  cookies and secure-context rules, two agents can use the same port, and nothing of the other machine can be reached;
- files: what a test uploads goes along just before the browser is told to read it, a download comes back before the test
  hears that it finished.

Before the browser there has answered once, nothing was read from the test runner, so any problem until then means the
browser simply starts here. After that a lost machine looks to the test like a browser crash: the test fails, says why,
and later browsers start here for a while.

Stdlib only.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import resource
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

import sbsandbox

PROTO = 1
WINDOW = 1 << 20       # bytes of one connection on their way before the other side has passed them on
CHUNK = 1 << 16
READY_S = 8.0          # a browser that hasn't answered there by then starts here
BEAT_S, SILENT_S = 2, 15
AWAY_S = 600           # after a lost machine
FULL_S = 30            # after one that has no room
STAY_S = 7 * 86400     # a project whose tests need something that can't move
FRESH_S = 7 * 86400    # how long a machine's copy of a browser counts as checked
ROOM = 3.0             # free (speed-weighted) cores on the other machine
RTT_MS = 5.0           # a slower or jumpier link (Wi-Fi) makes tests slower than a full machine does
FILE_MAX = 256 << 20
KIT_DAYS = 14
FULL = "it has no room for another browser"
TAKES = 0.7            # cores one test's browser uses on average
MEMORY = 4 << 30       # what one browser may use there
KITS = ".cache/treehouse/browsers"
SERVE = os.environ.get("TREEHOUSE_BROWSER_SERVE") or "/usr/lib/sharedbox/sharedbox-browser"   # (the variable: tests)
HEAD = struct.Struct(">cIQ")      # kind, connection, length
SYSTEM = "/run/current-system"
SLOTS = os.environ.get("TREEHOUSE_BROWSER_SLOTS") or "/run/treehouse/browsers"      # nix/parts/core.nix (the variable: tests)
CONF = os.environ.get("TREEHOUSE_CONF") or "/etc/sharedbox/sharedbox.conf"
PROBE = 2000000001     # the id of the one question asked before the test runner's first
ENV = re.compile(r"^(TZ|LANG|LC_\w+)$")


def loop(coro_of):
    """asyncio takes longer to load than ssh to connect or a browser to start, so it loads while they do."""
    global asyncio
    import asyncio
    asyncio.run(coro_of())


class No(Exception):
    """The browser starts here, for this reason."""


class Full(No):
    """That machine takes no more browsers now; another one may."""


def own_lock(path):
    """sbcommon.open_lock, without loading sbcommon while a test waits: only this account may open the file."""
    return os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+")


def say(text):
    with contextlib.suppress(OSError):
        os.write(2, f"[treehouse] {text}\n".encode())


# ---------- what may move ----------

def looked_at(argv):
    """(the browser's profile folder, local files the options name). Raises No."""
    args = argv[1:]
    if "--remote-debugging-pipe" not in args:
        raise No("only a browser driven over a pipe can move")
    if not any(a.split("=")[0] == "--headless" for a in args):
        raise No("it has a window")
    profile, files = "", []
    for a in args:
        name, _, v = a.partition("=")
        if name in ("--proxy-server", "--proxy-pac-url", "--proxy-auto-detect", "--host-resolver-rules"):
            raise No("the test uses its own proxy or name lookup")
        if name == "--user-data-dir":
            profile = v
        elif v.startswith("/") and os.path.isfile(v):
            if os.path.getsize(v) > FILE_MAX:
                raise No(f"{name} names a big file")
            files.append(v)
        elif any(p.startswith("/") and os.path.exists(p) for p in v.split(",")):
            raise No(f"{name} names a folder here")      # an extension
        elif not a.startswith("-") and not a.startswith("about:"):
            raise No("it opens a page by itself")
    if profile and os.path.isdir(profile) and os.listdir(profile):
        raise No("it has a saved profile")
    if profile and not re.match(r"^(playwright|puppeteer)", os.path.basename(profile)):
        raise No("its profile is kept")
    return profile, files


def sizes(d):
    out = []
    for r, dirs, names in os.walk(d):
        dirs.sort()
        for n in sorted(names):
            with contextlib.suppress(OSError):
                out.append((os.path.relpath(os.path.join(r, n), d), os.stat(os.path.join(r, n)).st_size))
    return out


FONTS = (".local/share/fonts", ".fonts", ".config/fontconfig")


def kit(exe, home):
    """What the other machine needs to show pages the same way: {"key", "dir": the browser's folder ("" when it's in the
    Nix store and has to be there already), "exe", "fonts": the account's own font folders}."""
    exe = os.path.realpath(exe)
    fonts = [f for f in FONTS if os.path.isdir(os.path.join(home, f))]
    d = "" if exe.startswith("/nix/store/") else os.path.dirname(exe)
    if d and not os.path.exists(os.path.join(d, "icudtl.dat")):
        raise No("not a browser treehouse knows")
    what = [exe if not d else [os.path.basename(exe), sizes(d)], [[f, sizes(os.path.join(home, f))] for f in fonts]]
    return {"key": hashlib.sha256(json.dumps(what).encode()).hexdigest()[:16], "dir": d, "exe": exe, "fonts": fonts}


def system_fonts():
    """The system's fonts, without their store paths; two machines with the same ones draw the same text."""
    r = subprocess.run(["fc-list", "--format", "%{file}|%{fontversion}|%{style}\n"], capture_output=True, text=True, timeout=30)
    rows = [re.sub(r"^/nix/store/[^/]*/", "", x) for x in r.stdout.splitlines() if x.startswith(("/nix/", "/usr/"))]
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()[:16]


# ---------- carrying ----------

def frame(kind, sid=0, body=b""):
    return HEAD.pack(kind, sid, len(body)) + body


class Mux:
    """Frames over one ssh connection. Each of the browser's connections is a numbered one here, and stops at WINDOW
    bytes until the far end has passed them on, so a slow one never holds up the others or fills memory."""

    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.conns, self.heard = {}, time.monotonic()

    def send(self, kind, sid=0, body=b""):
        self.w.write(frame(kind, sid, body))

    async def next(self):
        kind, sid, n = HEAD.unpack(await self.r.readexactly(HEAD.size))
        body = await self.r.readexactly(n) if n else b""
        self.heard = time.monotonic()
        return kind, sid, body

    async def beat(self, lost):
        while True:
            self.send(b"k")
            await asyncio.sleep(BEAT_S)
            if time.monotonic() - self.heard > SILENT_S:
                lost()
                return

    def join(self, sid, reader, writer):
        c = self.conns[sid] = Conn(self, sid, reader, writer)
        c.tasks = [asyncio.ensure_future(c.out()), asyncio.ensure_future(c.back())]

    def on(self, kind, sid, body):
        """A frame that belongs to a connection; False when it's something else."""
        if kind not in (b"d", b"e", b"w", b"x"):
            return False
        c = self.conns.get(sid)
        if c:
            c.got(kind, body)
        return True


class Conn:
    def __init__(self, mux, sid, reader, writer):
        self.mux, self.sid, self.r, self.w = mux, sid, reader, writer
        self.q, self.left, self.more = asyncio.Queue(), WINDOW, asyncio.Event()
        self.ends, self.tasks = 0, []

    def got(self, kind, body):
        if kind == b"d":
            self.q.put_nowait(body)
        elif kind == b"e":
            self.q.put_nowait(b"")
        elif kind == b"w":
            self.left += int.from_bytes(body, "big")
            self.more.set()
        else:
            self.gone(False)

    async def out(self):
        """From the socket here to the other side."""
        try:
            while b := await self.r.read(CHUNK):
                while self.left <= 0:
                    self.more.clear()
                    await self.more.wait()
                self.left -= len(b)
                self.mux.send(b"d", self.sid, b)
                await self.mux.w.drain()
            self.mux.send(b"e", self.sid)
            self.half()
        except OSError:
            self.gone()

    async def back(self):
        try:
            while b := await self.q.get():
                self.w.write(b)
                await self.w.drain()
                self.mux.send(b"w", self.sid, len(b).to_bytes(4, "big"))
            if self.w.can_write_eof():
                self.w.write_eof()
            self.half()
        except OSError:
            self.gone()

    def half(self):
        self.ends += 1
        if self.ends == 2:
            self.mux.conns.pop(self.sid, None)
            self.w.close()

    def gone(self, tell=True):
        if self.mux.conns.pop(self.sid, None):
            if tell:
                self.mux.send(b"x", self.sid)
            self.w.transport.abort()
            for t in self.tasks:
                if t is not asyncio.current_task():
                    t.cancel()


class Messages:
    """The debugging protocol's messages (each ends with a zero byte) out of a stream of bytes."""

    def __init__(self):
        self.parts = []

    def add(self, b):
        """The bytes of whole messages in b so far, as a list."""
        *whole, rest = b.split(b"\0")
        if whole:
            self.parts.append(whole[0])
            whole[0] = b"".join(self.parts)
            self.parts = []
        if rest:
            self.parts.append(rest)
        return whole


def raw(f, mode):
    return os.fdopen(f, mode, 0) if isinstance(f, int) else f


async def pipe_in(f):
    r = asyncio.StreamReader(limit=4 << 20)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(r), raw(f, "rb"))
    return r


async def pipe_out(f):
    here = asyncio.get_running_loop()
    t, p = await here.connect_write_pipe(asyncio.streams.FlowControlMixin, raw(f, "wb"))
    return asyncio.StreamWriter(t, p, None, here)


def file_frames(path, sent):
    """The frames that put a file on the other side at the same path. Unchanged ones go once."""
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_size > FILE_MAX:
        raise OSError("it isn't a file, or it is over 256 MB")
    if sent.get(path) == (st.st_size, st.st_mtime_ns):
        return
    with open(path, "rb") as f:
        first = True
        while (b := f.read(4 << 20)) or first:
            yield json.dumps({"p": path, "first": first, "ns": st.st_mtime_ns}).encode() + b"\n" + b
            first = False
    sent[path] = (st.st_size, st.st_mtime_ns)


def put_file(body):
    head, _, data = body.partition(b"\n")
    d = json.loads(head)
    os.makedirs(os.path.dirname(d["p"]), exist_ok=True)
    with open(d["p"], "wb" if d["first"] else "ab") as f:
        f.write(data)
    os.utime(d["p"], ns=(d["ns"], d["ns"]))


# ---------- here: in the browser's place ----------

class Store:
    """~/.sharedbox/route/browsers.json: which machine has which browser, which are away, which projects stay."""

    def __init__(self, home):
        self.path = os.path.join(home, ".sharedbox", "route", "browsers.json")
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)

    def read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def update(self, fn):
        with own_lock(self.path + ".lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            d = self.read()
            fn(d)
            tmp = f"{self.path}.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)

    def away(self, machine, why, secs=AWAY_S):
        self.update(lambda d: d.setdefault("away", {}).__setitem__(machine, {"until": time.time() + secs, "why": why}))

    def stays(self, root, why):
        self.update(lambda d: d.setdefault("stay", {}).__setitem__(root, {"at": time.time(), "why": why}))

    def count(self, machine, took):
        def add(d):
            r = d.setdefault("ran", {}).setdefault(machine, {"n": 0, "s": 0, "cpu": 0})
            r.update(n=r["n"] + 1, s=round(r["s"] + took["s"], 1), cpu=round(r["cpu"] + took["cpu"], 1), at=time.time())
        self.update(add)


def project(cwd):
    d = cwd
    while d != "/":
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return cwd


def survey(home, cache):
    """sbroute's view of the machines, at most 10 seconds old: a test run starts many browsers."""
    with contextlib.suppress(OSError, ValueError), open(cache) as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        d = json.load(f)
        if 0 <= time.time() - d["at"] < 10:
            return d["on"], d["rows"]
    import sbcommon as sb
    import sbroute
    cfg = sb.load_config()
    on = "browser" in sbroute.kinds_on(cfg, home) and bool(sb.boxes(cfg))
    rows, _ = sbroute.rooms(cfg, type("Job", (), {"home": home}), sbroute.Memory(home))
    rows = [{**{k: r[k] for k in ("name", "here", "ok", "score", "dest")}, "ssh": sbroute.ssh_argv(home, "b")} for r in rows]
    tmp = f"{cache}.{os.getpid()}"
    with contextlib.suppress(OSError):
        with open(tmp, "w") as f:
            json.dump({"at": time.time(), "on": on, "rows": rows}, f)
        os.replace(tmp, cache)
    return on, rows


def taken(cache, name):
    """Another browser is on its way there: several started at once, by one test run or by several agents, spread out
    instead of all choosing the machine that was emptiest a moment ago."""
    with contextlib.suppress(OSError, ValueError, KeyError), open(cache, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        d = json.load(f)
        for r in d["rows"]:
            if r["name"] == name:
                r["score"] = round(r["score"] - TAKES, 2)
        text = json.dumps(d)
        f.seek(0)
        f.write(text)
        f.truncate()


def choose(rows, known, away, key, now, system):
    """(the machine's row, or None, the machines worth getting ready): the roomiest one that has this browser, a quick
    link, and more room than here."""
    here = next((r["score"] for r in rows if r["here"]), 0.0)
    free = sorted((r for r in rows if not r["here"] and r["ok"] and r["score"] >= ROOM and r["score"] > here
                   and now > (away.get(r["name"]) or {}).get("until", 0)), key=lambda r: -r["score"])
    get, best = [], None
    for r in free:
        k = (known.get(r["name"]) or {}).get(key) or {}
        if not k or now - k["at"] > FRESH_S or k.get("system") != system:
            get.append(r)
        elif k.get("ok") and not best:
            best = r
    return best, get


def ssh(home):
    import sbroute
    return sbroute.ssh_argv(home, "b")


def start_here(argv, why=""):
    if why and os.environ.get("TREEHOUSE_ROUTE") == "why":
        say(f"the browser starts here: {why}")
    os.execv(argv[0], argv)


def main_browser(argv):
    """In place of `argv`: the same browser on the machine with room, or right here."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    try:
        if os.environ.get("TREEHOUSE_ROUTE") == "local":
            raise No("asked to")
        profile, files = looked_at(argv)
        store, root, now = Store(home), project(os.getcwd()), time.time()
        mem = store.read()
        s = (mem.get("stay") or {}).get(root)
        if s and now - s["at"] < STAY_S:
            raise No(s["why"])
        run = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "treehouse-route")
        os.makedirs(run, mode=0o700, exist_ok=True)
        k = kit(argv[0], home)
        cache = os.path.join(run, "browser-rooms.json")
        hello = {"v": PROTO, "key": k["key"], "exe": k["exe"], "dir": k["dir"], "fonts": k["fonts"], "home": home,
                 "user": pwd.getpwuid(os.getuid()).pw_name, "uid": os.getuid(), "host": socket.gethostname().split(".")[0],
                 "args": argv[1:], "profile": profile, "env": {n: v for n, v in os.environ.items() if ENV.match(n)}}
        full = ""
        while True:
            on, rows = survey(home, cache)
            if not on:
                raise No("moving browsers is off")
            row, get = choose(rows, mem.get("kits") or {}, mem.get("away") or {}, k["key"], now, os.path.realpath(SYSTEM))
            if get and not full:      # in the background, for the next ones
                subprocess.Popen([SERVE, "prepare", argv[0], *(f"{r['name']}={r['dest']}" for r in get)], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not row:
                raise No(full or "no other machine is ready with more room")
            taken(cache, row["name"])
            try:
                loop(Near(row, hello, files, store, root).go)
            except Full as e:       # the next roomiest, then
                full, mem = str(e), store.read()
    except No as e:
        start_here(argv, str(e))
    except Exception as e:  # noqa: BLE001 - whatever is wrong with treehouse, the browser starts
        start_here(argv, repr(e))


class Near:
    def __init__(self, row, hello, files, store, root):
        self.row, self.key, self.store, self.root = row, hello["key"], store, root
        self.sent, self.t0, self.over = {}, time.monotonic(), False
        self.p = subprocess.Popen([*row["ssh"], row["dest"], f"exec {shlex.quote(SERVE)} serve"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.first = [frame(b"F", 0, x) for f in files for x in file_frames(f, self.sent)] + \
            [frame(b"H", 0, json.dumps(hello).encode())]
        if not files:      # (with files it could block; the loop writes those)
            self.p.stdin.write(self.first.pop())

    async def go(self):
        self.m = Mux(await pipe_in(self.p.stdout), await pipe_out(self.p.stdin))
        for f in self.first:
            self.m.w.write(f)
        try:
            kind, body = await asyncio.wait_for(self.ready(), READY_S)
        except (TimeoutError, asyncio.TimeoutError, OSError, asyncio.IncompleteReadError):
            self.stop()
            self.store.away(self.row["name"], "it didn't answer")
            raise No(f"{self.row['name']} didn't answer") from None
        if kind != b"R":
            self.stop()
            why = json.loads(body).get("why") if kind == b"N" else "an odd answer"
            if why == FULL:
                self.store.away(self.row["name"], why, FULL_S)
                raise Full(f"{self.row['name']}: {why}")
            # its copy is gone or old: made again
            self.store.update(lambda d: ((d.get("kits") or {}).get(self.row["name"]) or {}).pop(self.key, None))
            self.store.away(self.row["name"], why)
            raise No(f"{self.row['name']}: {why}")
        # from here on the browser is there: nothing of the test runner's was read before this line
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            asyncio.get_running_loop().add_signal_handler(s, self.end, 128 + s)
        self.cmd, self.ans = await pipe_in(3), await pipe_out(4)
        tasks = [asyncio.ensure_future(self.commands()), asyncio.ensure_future(self.m.beat(self.lost))]
        try:
            await self.answers()
        except (OSError, asyncio.IncompleteReadError):
            self.lost()
        for t in tasks:
            t.cancel()

    async def ready(self):
        while True:
            kind, _, body = await self.m.next()
            if kind not in (b"k", b"O", b"E"):      # what the browser prints while it starts
                return kind, body

    def stop(self):
        with contextlib.suppress(ProcessLookupError):
            self.p.kill()

    def end(self, rc):
        self.stop()
        os._exit(rc)

    def lost(self):
        """The machine or the link is gone, and the browser with it. The test runner sees a crash."""
        if self.over:
            self.end(1)
        name = self.row["name"]
        say(f"the browser of this test ran on {name}, and the connection to it broke. The test failed because of that, not "
            "because of your code: run it again. Browsers start on this machine for the next 10 minutes.")
        with contextlib.suppress(OSError):
            self.store.away(name, "the connection broke during a test")
        self.end(1)

    def refuse(self, msg, why, stay=True):
        """An answer that says why, instead of a page or file that would quietly be another one."""
        d = json.loads(msg)
        why = f"treehouse ran this browser on {self.row['name']}, where {why}. " + \
            ("This project's browsers start here from now on: run it again." if stay else "")
        say(why)
        if stay:
            self.store.stays(self.root, why.partition(". ")[0])
        out = {"id": d.get("id"), "error": {"code": -32000, "message": why}}
        if d.get("sessionId"):
            out["sessionId"] = d["sessionId"]
        self.ans.write(json.dumps(out).encode() + b"\0")

    def along(self, msg):
        """What a command needs on the other side first. False: it was answered here."""
        top = msg[:400]
        if b"setFileInputFiles" in top:
            for f in json.loads(msg)["params"].get("files") or []:
                try:
                    names = [os.path.join(r, n) for r, _, ns in os.walk(f) for n in ns] if os.path.isdir(f) else [f]
                    for n in names:
                        for x in file_frames(n, self.sent):
                            self.m.send(b"F", 0, x)
                except OSError as e:
                    self.refuse(msg, f"{f} couldn't be copied ({e})", stay=False)
                    return False
        elif b'"file://' in top and b"Page.navigate" in top:
            self.refuse(msg, "it can't open files of this machine")
            return False
        elif b"createBrowserContext" in top and b'"proxyServer"' in msg:
            self.refuse(msg, "the proxy of this test can't be used")
            return False
        elif b"Extensions.loadUnpacked" in top:
            self.refuse(msg, "it can't load an extension from this machine")
            return False
        elif b"Browser.close" in top:
            self.over = True
        return True

    async def commands(self):
        """From the test runner to the browser."""
        got = Messages()
        while b := await self.cmd.read(1 << 20):
            out = [m for m in got.add(b) if self.along(m)]
            if out:
                self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                await self.m.w.drain()
        self.end(0)          # the test runner is gone

    async def answers(self):
        """From the browser to the test runner, and the browser's connections to the app."""
        while True:
            kind, sid, body = await self.m.next()
            if kind == b"C":
                self.ans.write(body)
                await self.ans.drain()
            elif self.m.on(kind, sid, body):
                pass
            elif kind == b"s":
                asyncio.ensure_future(self.open(sid, json.loads(body)))
            elif kind == b"F":
                put_file(body)
            elif kind in (b"O", b"E"):
                with contextlib.suppress(OSError):
                    os.write(1 if kind == b"O" else 2, body)
            elif kind == b"X":
                d = json.loads(body)
                with contextlib.suppress(OSError):
                    self.store.count(self.row["name"], {"s": time.monotonic() - self.t0, "cpu": d["cpu"]})
                self.stop()
                if d["rc"] < 0:
                    signal.signal(-d["rc"], signal.SIG_DFL) if -d["rc"] not in (9, 19) else None
                    os.kill(os.getpid(), -d["rc"])
                os._exit(d["rc"])

    async def open(self, sid, to):
        host = "localhost" if to["h"].endswith(".localhost") else to["h"]
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, to["p"], limit=CHUNK, happy_eyeballs_delay=0.2), 30)
        except socket.gaierror:
            self.m.send(b"o", sid, b"\4")
        except (OSError, TimeoutError, asyncio.TimeoutError):
            self.m.send(b"o", sid, b"\5")
        else:
            self.m.send(b"o", sid, b"\0")
            self.m.join(sid, r, w)


# ---------- there ----------

def exactly(n):
    b = b""
    while len(b) < n:
        x = os.read(0, n - len(b))
        if not x:
            sys.exit(1)
        b += x
    return b


def say_no(why):
    b = json.dumps({"why": why}).encode()
    os.write(1, HEAD.pack(b"N", 0, len(b)) + b)
    sys.exit(0)


def fine(h):
    """Whether a request has the shape it must have: its paths end up in the sandbox's mounts."""
    paths = [h.get("exe"), h.get("home"), *([h["dir"]] if h.get("dir") else [])]
    return bool(h.get("v") == PROTO and all(isinstance(p, str) and os.path.normpath(p) == p and p.count("/") >= 2 for p in paths)
                and re.fullmatch(r"[0-9a-f]{16}", str(h.get("key"))) and set(h["fonts"]) <= set(FONTS)
                and (h["exe"].startswith(h["dir"] + "/") if h["dir"] else h["exe"].startswith("/nix/store/"))
                and not re.match(r"/(nix|etc|usr|run|proc|dev|bin|lib|sys|var)/", (h["dir"] or "/home/x") + "/")
                and re.fullmatch(r"[a-z_][a-z0-9_.-]{0,31}", h["user"]) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", h["host"])
                and all(isinstance(a, str) for a in h["args"]))


def main_serve():
    """The other machine's side, over the account's own ssh: the request, then the sandbox with run_there in it."""
    files = []
    while True:
        kind, _, n = HEAD.unpack(exactly(HEAD.size))
        body = exactly(n)
        if kind == b"H":
            break
        if kind == b"F":
            files.append(body)
    h = json.loads(body)
    if not fine(h):
        say_no("a different treehouse version there")
    home = pwd.getpwuid(os.getuid()).pw_dir
    base = os.path.join(home, KITS, h["key"])
    if h["dir"]:
        if not os.path.exists(f"{base}/ready"):
            say_no("it doesn't have this browser yet")
        os.utime(f"{base}/ready")
    elif not os.path.exists(h["exe"]):
        say_no("this version of the browser isn't there")
    if not room() or take_slot() is None:
        say_no(FULL)
    fd = os.memfd_create("browser", 0)
    os.write(fd, json.dumps(dict(h, files=[f.decode("latin-1") for f in files])).encode())
    os.set_inheritable(fd, True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))      # a crash would leave the page's contents on this machine's disk
    with contextlib.suppress(OSError):
        with open("/proc/self/oom_score_adj", "w") as f:      # when memory runs out this goes before anyone's work
            f.write("900")
        os.nice(5)
    argv = [*group(), *sandbox_argv(h, base, fd)]
    os.execvp(argv[0], argv)


def setting(name):
    """One value from the settings file, the last one as everywhere (sbcommon.load_config, without loading it)."""
    v = ""
    with contextlib.suppress(OSError), open(CONF) as f:
        for ln in f:
            if ln.startswith(name + "="):
                v = ln.partition("=")[2].strip().strip("\"'")
    return v


def limit(cores):
    """How many browsers of other machines this one runs at a time, all accounts together."""
    v = setting("BROWSER_SLOTS")
    return min(int(v), 64) if v.isdigit() else max(1, cores // 2)


def room(load=None, cores=None, meminfo="/proc/meminfo"):
    """Whether this machine has a quarter of its cores and of its memory (3 GB at least) left for its own work."""
    cores, load = cores or os.cpu_count() or 1, os.getloadavg()[0] if load is None else load
    with open(meminfo) as f:
        m = {ln.split(":")[0]: int(ln.split()[1]) << 10 for ln in f if ln.startswith(("MemTotal", "MemAvailable"))}
    return load + TAKES <= cores - max(1, cores / 4) and m["MemAvailable"] >= max(3 << 30, m["MemTotal"] / 4)


def take_slot():
    """One of the machine's places for a browser. The files are root's and only readable, so nobody can swap one; the lock
    belongs to the browser's processes and ends with them. None: no place, or a machine that isn't set up for it."""
    for i in range(limit(os.cpu_count() or 1)):
        with contextlib.suppress(OSError):
            fd = os.open(f"{SLOTS}/{i}", os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fcntl.fcntl(fd, fcntl.F_DUPFD, 100)      # kept by what runs next, and off 3 and 4 (run_there)
            except OSError:
                pass
            finally:
                os.close(fd)
    return None


def group():
    """A group of its own for everything the browser starts, below this account's own work here. Chromium moves itself
    out of the group it was started in when it can ask systemd; in the sandbox there is no way to."""
    run = f"/run/user/{os.getuid()}"
    if not os.path.exists(f"{run}/systemd/private") or not shutil.which("systemd-run"):
        return []
    os.environ["XDG_RUNTIME_DIR"] = run
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=background.slice", "-p", "CPUWeight=20",
            "-p", f"MemoryMax={MEMORY}", "-p", "MemorySwapMax=0", "--"]


def sandbox_argv(h, base, fd):
    """This machine's system read-only, an empty home and /tmp, no processes of anyone, and no network at all."""
    a = [*sbsandbox.system_argv(h["host"], h["uid"]), "--unshare-net", "--tmpfs", "/tmp", "--dir", h["home"],
         "--dir", "/run/treehouse-user", "--ro-bind", os.path.dirname(os.path.abspath(__file__)), "/run/treehouse-lib"]
    if h["dir"]:
        a += ["--ro-bind", f"{base}/browser", h["dir"]]
    for i, f in enumerate(h["fonts"]):
        a += ["--ro-bind-try", f"{base}/fonts{i}", os.path.join(h["home"], f)]
    env = {n: v for n, v in os.environ.items() if re.match(r"^(PATH|NIX_LD\w*|LD_LIBRARY_PATH|LOCALE_ARCHIVE|TZDIR)$", n)}
    env.update({n: str(v) for n, v in h["env"].items() if ENV.match(n)}, HOME=h["home"], USER=h["user"], TMPDIR="/tmp",
               XDG_RUNTIME_DIR="/run/treehouse-user")
    a.append("--clearenv")
    for n, v in sorted(env.items()):
        a += ["--setenv", n, v]
    return [*a, "--chdir", "/tmp", "--", os.path.realpath(sys.executable), "-I", "-c",
            "import sys; sys.path.insert(0, '/run/treehouse-lib'); import sbbrowser; sbbrowser.run_there(int(sys.argv[1]))", str(fd)]


def run_there(fd):
    """Inside the sandbox: the browser, its proxy, and the frames to the agent's machine on stdin and stdout."""
    with os.fdopen(fd, "rb") as f:
        f.seek(0)
        h = json.loads(f.read())
    for x in h["files"]:
        put_file(x.encode("latin-1"))
    if h["profile"]:
        os.makedirs(h["profile"], mode=0o700, exist_ok=True)
    # the browser wants its pipes at 3 and 4: take those numbers before anything else does
    cr, cw = os.pipe()
    ar, aw = os.pipe()
    ends = [fcntl.fcntl(x, fcntl.F_DUPFD_CLOEXEC, 20) for x in (cr, cw, ar, aw)]
    for x in (cr, cw, ar, aw):
        os.close(x)
    for x in ends:
        with contextlib.suppress(OSError):
            fcntl.fcntl(x, fcntl.F_SETPIPE_SZ, 1 << 20)
    os.dup2(ends[0], 3)
    os.dup2(ends[3], 4)
    os.close(ends[0])
    os.close(ends[3])
    loop(Far(h, ends[1], ends[2]).go)


class Far:
    def __init__(self, h, cmd, ans):
        self.h, self.cmd_fd, self.ans_fd = h, cmd, ans
        self.n, self.waiting, self.folders, self.sent, self.names = 0, {}, [], {}, {}
        self.failed, self.used = b"ERR_CONNECTION_REFUSED", {}
        self.proxy = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.p = subprocess.Popen(
            [h["exe"], *[a for a in h["args"] if not a.startswith("--proxy-bypass-list")],
             f"--proxy-server=socks5://127.0.0.1:{self.proxy.getsockname()[1]}", "--proxy-bypass-list=<-loopback>"],
            pass_fds=(3, 4), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        os.close(3)
        os.close(4)
        os.write(cmd, json.dumps({"id": PROBE, "method": "Browser.getVersion"}).encode() + b"\0")

    async def go(self):
        inp = await pipe_in(0)
        self.m = Mux(inp, await pipe_out(1))
        await asyncio.start_server(self.socks, sock=self.proxy, limit=CHUNK)
        self.cmd, self.ans = await pipe_out(self.cmd_fd), await pipe_in(self.ans_fd)
        out = [asyncio.ensure_future(self.text(await pipe_in(f), kind)) for f, kind in ((self.p.stdout, b"O"), (self.p.stderr, b"E"))]
        asyncio.ensure_future(self.commands())
        asyncio.ensure_future(self.count())
        asyncio.ensure_future(self.m.beat(lambda: os._exit(1)))
        await self.answers()
        rc = await asyncio.to_thread(self.p.wait)
        await asyncio.wait(out, timeout=1)
        self.m.send(b"X", 0, json.dumps({"rc": rc, "cpu": round(sum(self.used.values()), 1)}).encode())
        await self.m.w.drain()
        await asyncio.sleep(2)       # the near side ends this
        os._exit(0)

    async def count(self):
        """Processor time of everything in the sandbox. Looked at now and then: Chromium's helpers end without anyone
        being told what they used."""
        while True:
            for p in filter(str.isdigit, os.listdir("/proc")):
                with contextlib.suppress(OSError, IndexError), open(f"/proc/{p}/stat") as f:
                    c = f.read().rsplit(")", 1)[1].split()
                    self.used[p] = (int(c[11]) + int(c[12])) / os.sysconf("SC_CLK_TCK")
            await asyncio.sleep(1)

    async def text(self, r, kind):
        while b := await r.read(CHUNK):
            self.m.send(kind, 0, b)

    async def commands(self):
        """From the agent's machine. When that is gone, everything here ends."""
        try:
            while True:
                kind, sid, body = await self.m.next()
                if kind == b"C":
                    if b"downloadPath" in body:
                        self.folder(body)
                    self.cmd.write(body)
                    await self.cmd.drain()
                elif self.m.on(kind, sid, body):
                    pass
                elif kind == b"o":
                    f = self.waiting.pop(sid, None)
                    if f and not f.done():
                        f.set_result(body[0])
                elif kind == b"F":
                    put_file(body)
        except (OSError, asyncio.IncompleteReadError):
            os._exit(1)

    def folder(self, body):
        for m in body.split(b"\0"):
            if b"setDownloadBehavior" in m[:400]:
                d = json.loads(m)["params"].get("downloadPath")
                if d and d not in self.folders:
                    os.makedirs(d, exist_ok=True)
                    self.folders.append(d)

    async def answers(self):
        got = Messages()
        while b := await self.ans.read(1 << 20):
            out = []
            for m in got.add(b):
                if self.n == 0 and m.startswith(b'{"id":%d' % PROBE):
                    self.m.send(b"R")
                    continue
                top = m[:400]
                if b'"Browser.download' in top:
                    if out:
                        self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                        out = []
                    await self.download(json.loads(m))
                elif len(m) < 8192 and b"ERR_SOCKS_CONNECTION_" in m:      # the errors it would have had there
                    m = m.replace(b"ERR_SOCKS_CONNECTION_FAILED", self.failed)
                out.append(m)
            if out:
                self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                await self.m.w.drain()

    async def download(self, d):
        """A finished download's file goes ahead of the news that it finished."""
        p = d.get("params") or {}
        if d.get("method") == "Browser.downloadWillBegin":
            self.names[p.get("guid")] = p.get("suggestedFilename") or ""
        elif p.get("state") == "completed":
            for f in [os.path.join(x, n) for x in self.folders for n in (p["guid"], self.names.get(p["guid"])) if n]:
                if os.path.isfile(f):
                    out = list(file_frames(f, self.sent))
                    os.unlink(f)
                    for x in out:
                        self.m.send(b"F", 0, x)
                    await self.m.w.drain()
                    return

    async def socks(self, r, w):
        """One connection of the browser: where to, then the agent's machine opens it."""
        try:
            _, n = await r.readexactly(2)
            await r.readexactly(n)
            w.write(b"\5\0")
            _, cmd, _, kind = await r.readexactly(4)
            if kind == 1:
                host = socket.inet_ntop(socket.AF_INET, await r.readexactly(4))
            elif kind == 4:
                host = socket.inet_ntop(socket.AF_INET6, await r.readexactly(16))
            else:
                host = (await r.readexactly((await r.readexactly(1))[0])).decode()
            port = int.from_bytes(await r.readexactly(2), "big")
            if cmd != 1:
                w.close()
                return
            self.n += 1
            sid = self.n
            f = self.waiting[sid] = asyncio.get_running_loop().create_future()
            self.m.send(b"s", sid, json.dumps({"h": host, "p": port}).encode())
            code = await f
            w.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))
            if code:       # the browser has one error for all of these; the test sees the one it would have had there
                self.failed = b"ERR_NAME_NOT_RESOLVED" if code == 4 else b"ERR_CONNECTION_REFUSED"
                w.close()
                return
            self.m.join(sid, r, w)
        except (OSError, asyncio.IncompleteReadError):
            w.close()


# ---------- getting a machine ready ----------

def main_ready(key):
    """There, asked by prepare: what this machine has, and room for the copy. Browsers nobody used for a while go."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    base = os.path.join(home, KITS)
    os.makedirs(os.path.join(base, key), mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    for n in os.listdir(base):
        with contextlib.suppress(OSError):
            old = time.time() - os.stat(os.path.join(base, n, "ready")).st_mtime > KIT_DAYS * 86400
            if old and n != key and re.fullmatch(r"[0-9a-f]{16}", n):
                shutil.rmtree(os.path.join(base, n))
    disk = os.statvfs(home)
    print(json.dumps({"v": PROTO, "fonts": system_fonts(), "tools": bool(shutil.which("bwrap") and shutil.which("rsync")),
                      "disk": disk.f_bavail / disk.f_blocks > 0.1}))


def main_echo():
    while b := os.read(0, 4096):
        os.write(1, b)


def link_ms(argv):
    """The slowest-but-one of 40 short round trips over ssh."""
    p = subprocess.Popen([*argv, f"exec {shlex.quote(SERVE)} echo"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, bufsize=0)
    times = []
    try:
        for _ in range(41):
            t = time.monotonic()
            p.stdin.write(b"x" * 200)
            if not p.stdout.read(1):
                return 1e9
            left = 199
            while left:
                left -= len(p.stdout.read(left))
            times.append((time.monotonic() - t) * 1000)
            time.sleep(0.02)
    except OSError:
        return 1e9
    finally:
        p.kill()
        p.wait()
    return sorted(times[1:])[-2]


def prepare(exe, name, dest, home):
    """The browser and the account's fonts on that machine, and whether it is worth using. The record to keep."""
    k, argv = kit(exe, home), [*ssh(home), dest]
    r = subprocess.run([*argv, f"exec {shlex.quote(SERVE)} ready {k['key']}"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=60)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return k["key"], {"ok": False, "why": "it doesn't answer, or runs an older treehouse"}
    if d.get("v") != PROTO or not d["tools"] or not d["disk"]:
        return k["key"], {"ok": False, "why": "its disk is nearly full" if not d.get("disk") else "a tool is missing there"}
    if d["fonts"] != system_fonts():
        return k["key"], {"ok": False, "why": "its fonts aren't the same"}
    ms = link_ms(argv)
    if ms > RTT_MS:
        return k["key"], {"ok": False, "why": f"the link is slow ({ms:.0f} ms)"}
    e = shlex.join(ssh(home))
    todo = [(k["dir"], "browser")] if k["dir"] else []
    todo += [(os.path.join(home, f), f"fonts{i}") for i, f in enumerate(k["fonts"])]
    for src, to in todo:
        subprocess.run(["rsync", "-aL", "--delete", "-e", e, src + "/", f"{dest}:{KITS}/{k['key']}/{to}/"], check=True,
                       stdin=subprocess.DEVNULL, timeout=900)
    subprocess.run([*argv, f"touch {KITS}/{k['key']}/ready"], check=True, stdin=subprocess.DEVNULL, timeout=30)
    return k["key"], {"ok": True, "ms": round(ms, 1)}


def main_prepare(exe, dests):
    home = pwd.getpwuid(os.getuid()).pw_dir
    store = Store(home)
    with own_lock(store.path + ".prepare") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        for x in dests:
            name, _, dest = x.partition("=")
            try:
                key, rec = prepare(exe, name, dest or name, home)
            except No:
                return
            except (OSError, subprocess.SubprocessError) as e:
                key, rec = kit(exe, home)["key"], {"ok": False, "why": str(e)[:200]}
            rec.update(at=time.time(), system=os.path.realpath(SYSTEM), browser=os.path.basename(os.path.dirname(os.path.dirname(exe))))
            store.update(lambda d, n=name, k=key, r=rec: d.setdefault("kits", {}).setdefault(n, {}).__setitem__(k, r))
            print(f"{name}: {json.dumps(rec)}")


def lines(home, now=None):
    """What `box route` says about browsers."""
    d, now, out = Store(home).read(), now or time.time(), []
    for m, r in sorted((d.get("ran") or {}).items()):
        out.append(f"  {m}: {r['n']} browsers ran there, {r['cpu'] / 60:.0f} processor-minutes that this machine didn't spend")
    for m, ks in sorted((d.get("kits") or {}).items()):
        out += [f"  {m}: not used for {r['browser']}: {r.get('why')}" for r in ks.values() if not r.get("ok")]
    for m, a in sorted((d.get("away") or {}).items()):
        if now < a.get("until", 0):
            out.append(f"  {m}: not used for a few minutes: {a['why']}")
    for p, s in sorted((d.get("stay") or {}).items()):
        if now - s["at"] < STAY_S:
            out.append(f"  {os.path.basename(p)}: its browsers stay here: {s['why']}")
    return out
