"""A test browser on another machine, while the app, the database and the test runner stay where the agent is
(docs/multibox.md, "Browsers that move").

Playwright starts Chromium as a child process and talks to it over two pipes (`--remote-debugging-pipe`, file descriptors
3 and 4). The hook (browser-hook.cjs) puts `sharedbox-browser` in the browser's place. That starts the same
browser on a machine with room and carries everything over one ssh connection:
- the two debugging pipes, so there is no debugging port on any machine, for anyone;
- the browser's network. It runs in a network namespace of its own whose only card is a wire to the agent's machine, where
  passt makes the connections. The browser connects by itself, to the real addresses: what it allows a public or a local
  page, its errors, WebRTC and a proxy the test sets are the same as here. Every port that listens on this machine's
  loopback listens on the browser's loopback too (Ports), so `localhost:3000` is the agent's own app;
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
import ipaddress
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

PROTO = 2
WINDOW = 1 << 20       # bytes of one connection on their way before the other side has passed them on
CHUNK = 1 << 16
HOLD = 256 << 20       # what is kept for a test runner that is busy with something else
NET_MAX = 8 << 20      # packets waiting for the wire; more are dropped, as any network does
READY_S = 8.0          # a browser that hasn't answered there by then starts here
BEAT_S, SILENT = 2, 8  # a side that says nothing for this many beats is gone
AWAY_S = 600           # after a lost machine, or a check of one that failed
FULL_S = 30            # after one that has no room
STAY_S = 7 * 86400     # a project whose tests need something that can't move
CHECK_S = 86400        # how long a machine's copy of a browser and its link count as checked
FRESH_S = 7 * 86400    # and how long they are used while they are checked again
ROOM = 3.0             # free (speed-weighted) cores on the other machine
RTT_MS = 5.0           # a slower link (Wi-Fi) makes tests slower than a full machine does
COPY_KBS = 40000       # copying a browser leaves room on the link for the ones that run
FILE_MAX = 256 << 20
KIT_DAYS = 14
FULL = "it has no room for another browser"
TAKES = 0.7            # cores one test's browser uses on average
MEMORY = 2 << 30       # what one browser may use there
SHARE = 0.6            # of the machine's memory, for all browsers together (nix/parts/browsers.nix has it too)
KITS = ".cache/treehouse/browsers"
SERVE = os.environ.get("TREEHOUSE_BROWSER_SERVE") or "/usr/lib/sharedbox/sharedbox-browser"   # (the variable: tests)
HEAD = struct.Struct(">cIQ")      # kind, connection, length
SYSTEM = "/run/current-system"
PLACES = os.environ.get("TREEHOUSE_BROWSER_PLACES") or "/run/treehouse/browsers.sock"      # (the variable: tests)
GROUP = "/sys/fs/cgroup/browsers.slice"
CONF = os.environ.get("TREEHOUSE_CONF") or "/etc/sharedbox/sharedbox.conf"
PROBE = 2000000001     # the id of the one question asked before the test runner's first
ENV = re.compile(r"^(TZ|LANG|LANGUAGE|LC_\w+|(https?|ftp|all|no)_proxy|(HTTPS?|FTP|ALL|NO)_PROXY|DISPLAY)$")
BOX = "/tmp/treehouse"      # files there: up/N/NAME (uploads), down/N/NAME (downloads), profile
# the browser's own end of the wire, the gateway and the name server; ranges nobody uses for a real network
NET4, NET6 = ("192.0.0.2", "192.0.0.1", "192.0.0.3"), ("2001:db8::2", "2001:db8::1")
MTU = 65520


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

INPUTS = ("--use-file-for-fake-video-capture", "--use-file-for-fake-audio-capture")


def looked_at(argv):
    """(its options as they are there, files they name: {path here: path there}). Raises No."""
    args, files = [], {}
    if "--remote-debugging-pipe" not in argv:
        raise No("only a browser driven over a pipe can move")
    if not any(a.split("=")[0] == "--headless" for a in argv):
        raise No("it has a window")
    for a in argv[1:]:
        name, _, v = a.partition("=")
        path, mark, more = v.partition("%")       # sound.wav%noloop
        if name == "--user-data-dir":
            if os.path.isdir(v) and os.listdir(v):
                raise No("it has a saved profile")
            if not re.match(r"^(playwright|puppeteer)", os.path.basename(v)):
                raise No("its profile is kept")
            a = f"{name}={BOX}/profile"
        elif name in INPUTS and os.path.isfile(path):
            if os.path.getsize(path) > FILE_MAX:
                raise No(f"{name} names a big file")
            to = files.setdefault(os.path.abspath(path), f"up/{len(files)}/{os.path.basename(path)}")
            a = f"{name}={BOX}/{to}{mark}{more}"
        elif any(p.startswith(("/", "file:")) for p in v.split(",")):
            raise No(f"{name} names a file or folder here")      # an extension, a log
        elif not a.startswith("-") and not a.startswith("about:"):
            raise No("it opens a page by itself")
        args.append(a)
    return args, files


def time_zone(path="/etc/localtime"):
    """This machine's time zone: the other one may have another."""
    for p in (os.path.realpath(path), os.readlink(path) if os.path.islink(path) else ""):
        if m := re.search(r"zoneinfo/(.+)$", p):
            return m.group(1)
    if os.path.exists(path):
        raise No("this machine's time zone has no name")
    return "UTC"


def dead_display(name):
    """Whether $DISPLAY names a screen that isn't there: even a headless Chromium asks for it and then has no WebGL. One that is
    there makes no difference, and the other machine doesn't have it."""
    m = re.match(r"^(unix)?:(\d+)(\.\d+)?$", name)
    for at in (f"\0/tmp/.X11-unix/X{m.group(2)}", f"/tmp/.X11-unix/X{m.group(2)}") if m else ():
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as s:
            s.connect(at)
            return False
    return bool(name)


def names_here():
    """How this machine finds addresses: (its hosts file, its resolver settings with the wire's name server)."""
    out = []
    for path in ("/etc/hosts", "/etc/resolv.conf"):
        with contextlib.suppress(OSError), open(path, errors="replace") as f:
            out.append(f.read())
            continue
        out.append("")
    keep = [ln for ln in out[1].splitlines() if re.match(r"\s*(search|domain|options)\b", ln)]
    if re.search(r"^\s*nameserver\b", out[1], re.M):
        keep.insert(0, f"nameserver {NET4[2]}")
    return out[0], "\n".join(keep) + "\n"


def listening():
    """The TCP ports open on this machine's loopback: [family, address, port] each. Asked from the kernel directly, listeners
    only: /proc/net/tcp lists every connection, too much to read ten times a second."""
    got = set()
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4) as s:       # NETLINK_SOCK_DIAG
        for fam in (socket.AF_INET, socket.AF_INET6):
            s.send(struct.pack("=IHHII", 72, 20, 0x301, 0, 0) + struct.pack("=BBBBI", fam, 6, 0, 0, 1 << 10) + bytes(48))
            more = True
            while more:
                b = s.recv(1 << 20)
                while len(b) >= 16:
                    n, kind = struct.unpack_from("=IH", b)
                    if kind != 20:       # the end, or an error
                        more = False
                        break
                    ip = ipaddress.ip_address(b[24:28] if fam == socket.AF_INET else b[24:40])
                    port = int.from_bytes(b[20:22], "big")
                    if fam == socket.AF_INET6 and ip.ipv4_mapped:
                        ip = ip.ipv4_mapped
                    if ip.is_unspecified:
                        got.add((4, "0.0.0.0", port))
                        if fam == socket.AF_INET6:
                            got.add((6, "::", port))
                    elif ip.is_loopback:
                        got.add((ip.version, str(ip), port))
                    b = b[(n + 3) & ~3:]
    every = {(v, p) for v, a, p in got if a in ("0.0.0.0", "::")}
    return sorted([v, a, p] for v, a, p in got if (v, p) not in every or a in ("0.0.0.0", "::"))


def has_ipv6():
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.connect(("2001:4860:4860::8888", 53))      # sends nothing
        return True
    except OSError:
        return False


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
    """Frames over one ssh connection. Each of the browser's connections to localhost is a numbered one here, and stops at
    WINDOW bytes until the far end has passed them on, so a slow one never holds up the others or fills memory."""

    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.conns, self.quiet, self.busy = {}, 0, False

    def send(self, kind, sid=0, body=b""):
        self.w.write(frame(kind, sid, body))

    async def next(self):
        kind, sid, n = HEAD.unpack(await self.r.readexactly(HEAD.size))
        body = await self.r.readexactly(n) if n else b""
        self.quiet = 0
        return kind, sid, body

    async def beat(self, lost, most=SILENT):
        """Counted in beats, not by the clock: a process that was paused (the check queue does that) wasn't listening. Nor
        is one that waits for its own test runner or browser."""
        while True:
            self.send(b"k")
            await asyncio.sleep(BEAT_S)
            self.quiet = 0 if self.busy else self.quiet + 1
            if self.quiet > most:
                lost()
                return

    async def hand(self, w, body):
        """To the test runner or the browser: kept for it up to HOLD while it doesn't read, so the rest goes on."""
        w.write(body)
        self.busy = True
        await w.drain()
        self.busy = False

    def join(self, sid):
        """What the other side sends for this connection is kept from now on; Conn.start when it is open here."""
        c = self.conns[sid] = Conn(self, sid)
        return c

    def on(self, kind, sid, body):
        """A frame that belongs to a connection; False when it's something else."""
        if kind not in (b"d", b"e", b"w", b"x"):
            return False
        c = self.conns.get(sid)
        if c:
            c.got(kind, body)
        return True


class Conn:
    def __init__(self, mux, sid):
        self.mux, self.sid, self.r, self.w = mux, sid, None, None
        self.q, self.left, self.more = asyncio.Queue(), WINDOW, asyncio.Event()
        self.ends, self.tasks = 0, []

    def start(self, reader, writer):
        self.r, self.w = reader, writer
        if self.mux.conns.get(self.sid) is not self:      # the browser gave up meanwhile
            writer.transport.abort()
            return
        self.tasks = [asyncio.ensure_future(self.out()), asyncio.ensure_future(self.back())]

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
            if not self.w:
                return
            # closed with a reset, as the other end was
            with contextlib.suppress(OSError):
                self.w.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            for t in self.tasks:
                if t is not asyncio.current_task():
                    t.cancel()
            self.w.transport.abort()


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


async def pipe_out(f, high=None):
    here = asyncio.get_running_loop()
    t, p = await here.connect_write_pipe(asyncio.streams.FlowControlMixin, raw(f, "wb"))
    t.set_write_buffer_limits(high)
    return asyncio.StreamWriter(t, p, None, here)


def file_frames(path, to):
    """The frames that put a file on the other side as `to`, under BOX."""
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise OSError("it isn't a file")
    if st.st_size > FILE_MAX:
        raise OSError("it is over 256 MB")
    with open(path, "rb") as f:
        first = True
        while (b := f.read(4 << 20)) or first:
            yield json.dumps({"p": to, "first": first, "ns": st.st_mtime_ns}).encode() + b"\n" + b
            first = False


def put_file(body):
    """There, for the browser to read."""
    head, _, data = body.partition(b"\n")
    d = json.loads(head)
    path = os.path.join(BOX, d["p"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if d["first"] else "ab") as f:
        f.write(data)
    os.utime(path, ns=(d["ns"], d["ns"]))


def save_download(folders, body):
    """Here. What comes from there isn't trusted: only a plain name, only in a folder the test runner itself named, and never
    through a link."""
    head, _, data = body.partition(b"\n")
    d = json.loads(head)
    n, name = d["d"], d["n"]
    if type(n) is not int or not 0 <= n < len(folders) or type(name) is not str or name in ("", ".", "..") or re.search(r"[/\0]", name):
        raise ValueError("a download with an odd name")
    os.makedirs(folders[n], exist_ok=True)
    at = os.open(folders[n], os.O_RDONLY | os.O_DIRECTORY)
    try:
        how = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_TRUNC if d["first"] else os.O_APPEND)
        fd = os.open(name, how, 0o666, dir_fd=at)
    finally:
        os.close(at)
    with os.fdopen(fd, "wb") as f:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            f.write(data)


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


def choose(rows, known, away, key, now, system):
    """(the machine's row, or None, the machines worth getting ready): the roomiest one that has this browser, a quick
    link, and more room than here."""
    here = next((r["score"] for r in rows if r["here"]), 0.0)
    free = sorted((r for r in rows if not r["here"] and r["ok"] and r["score"] >= ROOM and r["score"] > here
                   and now > (away.get(r["name"]) or {}).get("until", 0)), key=lambda r: -r["score"])
    get, best = [], None
    for r in free:
        k = (known.get(r["name"]) or {}).get(key) or {}
        if k.get("system") != system or now > k.get("until", 0):
            get.append(r)
        if k.get("ok") and k["system"] == system and now - k["at"] < FRESH_S and not best:
            best = r
    return best, get


def ssh(home, own="b"):
    import sbroute
    return sbroute.ssh_argv(home, own)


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
        if os.path.exists(os.path.join(home, ".sharedbox", "route", "browsers-off")):
            raise No("turned off (box route browsers on)")
        args, files = looked_at(argv)
        if not shutil.which("passt"):
            raise No("passt isn't installed")
        store, root, now = Store(home), project(os.getcwd()), time.time()
        mem = store.read()
        s = (mem.get("stay") or {}).get(root)
        if s and now - s["at"] < STAY_S:
            raise No(s["why"])
        run = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "treehouse-route")
        os.makedirs(run, mode=0o700, exist_ok=True)
        k = kit(argv[0], home)
        cache = os.path.join(run, "browser-rooms.json")
        hosts, dns = names_here()
        env = {n: v for n, v in os.environ.items() if ENV.match(n)}
        env.setdefault("TZ", time_zone())
        if not dead_display(env.get("DISPLAY", "")):
            env.pop("DISPLAY", None)
        hello = {"v": PROTO, "key": k["key"], "exe": k["exe"], "dir": k["dir"], "fonts": k["fonts"], "home": home,
                 "user": pwd.getpwuid(os.getuid()).pw_name, "uid": os.getuid(), "host": socket.gethostname().split(".")[0],
                 "args": args, "env": env, "hosts": hosts, "dns": dns, "ipv6": has_ipv6(), "ports": listening()}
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
        self.sent, self.folders, self.over, self.ports = {}, [], False, hello["ports"]
        self.err = os.memfd_create("err")
        self.p = subprocess.Popen([*row["ssh"], row["dest"], f"exec {shlex.quote(SERVE)} serve"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=self.err, bufsize=0)
        # the end of the browser's wire: passt makes its connections from this machine, as this account. It ends with us:
        # its side of the socket closes
        self.net, wire = socket.socketpair()
        self.passt = subprocess.Popen(
            ["passt", "-f", "-q", "-F", str(wire.fileno()), "-a", NET4[0], "-n", "29", "-g", NET4[1], "--dns-forward", NET4[2],
             *(["-a", NET6[0], "-g", NET6[1]] if hello["ipv6"] else ["-4"]), "-m", str(MTU), "--no-map-gw", "--no-dhcp",
             "--no-ndp", "--no-dhcpv6", "--no-ra", "-t", "none", "-u", "none"],
            pass_fds=[wire.fileno()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wire.close()
        self.first = [frame(b"F", 0, x) for f, to in files.items() for x in file_frames(f, to)] + \
            [frame(b"H", 0, json.dumps(hello).encode())]
        self.ups = len(files)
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
            said = os.pread(self.err, 1 << 16, 0).decode(errors="replace").strip().splitlines()
            why = "it didn't answer" + (f" ({said[-1][:200]})" if said else "")
            self.store.away(self.row["name"], why)
            raise No(f"{self.row['name']}: {why}") from None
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
        self.cmd, self.ans = await pipe_in(3), await pipe_out(4, HOLD)
        net_in, self.net_out = await asyncio.open_connection(sock=self.net)
        self.tasks = [asyncio.ensure_future(t) for t in (
            self.commands(), self.m.beat(self.lost), self.packets(net_in), self.watch_ports())]
        try:
            await self.answers()
        except (OSError, asyncio.IncompleteReadError):
            self.lost()

    async def ready(self):
        while True:
            kind, _, body = await self.m.next()
            if kind not in (b"k", b"O", b"E", b"n"):      # what the browser prints and asks while it starts
                return kind, body

    def stop(self):
        for p in (self.p, self.passt):
            with contextlib.suppress(ProcessLookupError):
                p.kill()

    def end(self, rc):
        self.stop()
        os._exit(rc)

    def lost(self):
        """The machine or the link is gone, and the browser with it. The test runner sees a crash."""
        if self.over:
            self.end(1)
        name = self.row["name"]
        say(f"the browser of this test ran on {name} and is gone: the machine, the connection to it or treehouse's part there "
            "ended. The test failed because of that, not because of your code: run it again. Browsers start on this machine "
            "for the next 10 minutes.")
        with contextlib.suppress(OSError):
            self.store.away(name, "a browser there was lost during a test")
        self.end(1)

    def refuse(self, msg, why):
        """An answer that says why, instead of a page or file that would quietly be another one."""
        d = json.loads(msg)
        why = f"treehouse ran this browser on {self.row['name']}, where {why}. This project's browsers start here from now on: " \
            "run it again."
        say(why)
        self.store.stays(self.root, why.partition(". ")[0])
        out = {"id": d.get("id"), "error": {"code": -32000, "message": why}}
        if d.get("sessionId"):
            out["sessionId"] = d["sessionId"]
        self.ans.write(json.dumps(out).encode() + b"\0")

    def upload(self, path):
        """Its path there. A file or folder that hasn't changed goes once."""
        path = os.path.abspath(path)
        files = [os.path.join(r, n) for r, _, ns in sorted(os.walk(path)) for n in ns] if os.path.isdir(path) else [path]
        now = [(f, os.stat(f).st_size, os.stat(f).st_mtime_ns) for f in files]
        old, to = self.sent.get(path, (None, ""))
        if old != now:
            to = f"up/{self.ups}/{os.path.basename(path)}"
            self.ups += 1
            for f in files:
                for x in file_frames(f, to + f[len(path):]):
                    self.m.send(b"F", 0, x)
            self.sent[path] = (now, to)
        return f"{BOX}/{to}"

    def along(self, msg):
        """A command as it is there, with the files it names sent ahead. None: it was answered here."""
        top = msg[:400]
        if b"setFileInputFiles" in top or (b"dispatchDragEvent" in top and b'"files"' in msg):
            d = json.loads(msg)
            at = d["params"] if b"setFileInputFiles" in top else d["params"].get("data") or {}
            try:
                at["files"] = [self.upload(f) for f in at.get("files") or []]
            except OSError as e:
                self.refuse(msg, f"a file to upload couldn't be copied ({e})")
                return None
            return json.dumps(d).encode()
        if b"etDownloadBehavior" in top:
            d = json.loads(msg)
            if folder := d["params"].get("downloadPath"):
                if folder not in self.folders:
                    self.folders.append(folder)
                d["params"]["downloadPath"] = f"{BOX}/down/{self.folders.index(folder)}"
            return json.dumps(d).encode()
        if b'"file:' in top and (b"Page.navigate" in top or b"createTarget" in top):
            self.refuse(msg, "it can't open files of this machine")
            return None
        if b"Extensions.loadUnpacked" in top:
            self.refuse(msg, "it can't load an extension from this machine")
            return None
        if b"Browser.close" in top:
            self.over = True
        return msg

    async def commands(self):
        """From the test runner to the browser."""
        got = Messages()
        while b := await self.cmd.read(1 << 20):
            out = [x for m in got.add(b) if (x := self.along(m)) is not None]
            if out:
                self.tell_ports()       # a server the test has just started or stopped
                self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                await self.m.w.drain()
        self.end(0)          # the test runner is gone

    def tell_ports(self):
        now = listening()
        if now != self.ports:
            self.ports = now
            self.m.send(b"L", 0, json.dumps(now).encode())

    async def watch_ports(self):
        while True:
            await asyncio.sleep(0.1)
            self.tell_ports()

    async def packets(self, r):
        while b := await r.read(1 << 18):
            self.m.send(b"n", 0, b)
            await self.m.w.drain()

    async def answers(self):
        """From the browser to the test runner, and the browser's network."""
        while True:
            kind, sid, body = await self.m.next()
            if kind == b"C":
                if self.folders and len(body) < 1 << 16 and b"Progress" in body:      # filePath of a finished download
                    for i, f in enumerate(self.folders):
                        body = body.replace(f'"{BOX}/down/{i}/'.encode(), json.dumps(f.rstrip("/") + "/").encode()[:-1])
                await self.m.hand(self.ans, body)
            elif self.m.on(kind, sid, body):
                pass
            elif kind == b"n":
                if self.net_out.transport.get_write_buffer_size() < NET_MAX:
                    self.net_out.write(body)
            elif kind == b"s":
                asyncio.ensure_future(self.open(self.m.join(sid), json.loads(body)))      # joined now: its data may be next
            elif kind == b"F":
                try:
                    save_download(self.folders, body)
                except (OSError, ValueError, KeyError, TypeError) as e:
                    say(f"a download from the browser on {self.row['name']} wasn't saved: {e}")
            elif kind in (b"O", b"E"):
                with contextlib.suppress(OSError):
                    os.write(1 if kind == b"O" else 2, body)
            elif kind == b"M":
                say(f"the browser of this test ran on {self.row['name']}, where a page needed more than the {MEMORY >> 30} GB "
                    "a browser gets there and was stopped. This project's browsers start here from now on: run it again.")
                self.store.stays(self.root, f"a page needed more than {MEMORY >> 30} GB")
            elif kind == b"X":
                rc = json.loads(body)["rc"]
                self.ans.transport.set_write_buffer_limits(0)
                self.m.busy = True
                await self.ans.drain()
                self.stop()
                if rc < 0:
                    signal.signal(-rc, signal.SIG_DFL) if -rc not in (9, 19) else None
                    os.kill(os.getpid(), -rc)
                os._exit(rc)

    async def open(self, c, to):
        """A connection to localhost."""
        try:
            if not ipaddress.ip_address(to["h"]).is_loopback:
                raise OSError
            r, w = await asyncio.wait_for(asyncio.open_connection(to["h"], int(to["p"]), limit=CHUNK), 30)
        except (OSError, ValueError, TimeoutError, asyncio.TimeoutError):
            c.gone()
        else:
            c.start(r, w)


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
                and all(isinstance(a, str) for a in (*h["args"], *h["env"], *h["env"].values(), h["hosts"], h["dns"]))
                and all(map(ENV.match, h["env"])))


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
    if (why := ask_place()):
        say_no(why)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))      # a crash would leave the page's contents on this machine's disk
    keep = []
    all_of_it = json.dumps(dict(h, files=[f.decode("latin-1") for f in files]))
    for name, text in (("browser", all_of_it), ("hosts", h["hosts"]), ("dns", h["dns"])):
        keep.append(os.memfd_create(name, 0))
        os.write(keep[-1], text.encode())
        os.lseek(keep[-1], 0, os.SEEK_SET)
    keep.append(wire(h["ipv6"]))
    for fd in keep:
        os.set_inheritable(fd, True)
    argv = sandbox_argv(h, base, *keep)
    os.execvp(argv[0], argv)


def ask_place():
    """"" when this process now is in the machine's group for browsers (main_place), else why not."""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(PLACES)
            said = s.recv(100).decode()
    except OSError:
        return "it isn't set up for browsers"
    return "" if said == "ok" else said or "it couldn't make a place for the browser"


def wire(ipv6):
    """A network namespace with loopback and one card, whose cable is the descriptor this returns. Made before the sandbox, in a
    user namespace of its own, so nothing in the sandbox needs or has any privilege."""
    uid, gid = os.getuid(), os.getgid()
    os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    for name, text in (("setgroups", "deny"), ("uid_map", f"0 {uid} 1"), ("gid_map", f"0 {gid} 1")):
        with open(f"/proc/self/{name}", "w") as f:
            f.write(text)
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    fcntl.ioctl(fd, 0x400454ca, struct.pack("16sH22x", b"eth0", 0x1002))      # TUNSETIFF: whole frames, no extra header
    # complete before the browser starts, and nothing by itself later: the address the kernel would add to the card a second
    # after it is up makes Chromium stop every request that is on its way (ERR_NETWORK_CHANGED)
    todo = ["link set lo up", "link set eth0 addrgenmode none", f"link set eth0 mtu {MTU} up", f"addr add {NET4[0]}/29 dev eth0", f"route add default via {NET4[1]}"]
    if ipv6:
        todo += [f"addr add {NET6[0]}/64 dev eth0 nodad", f"route add ::/0 via {NET6[1]} dev eth0"]
    subprocess.run(["ip", "-batch", "-"], input="\n".join(todo) + "\n", text=True, check=True, stdout=subprocess.DEVNULL)
    with open("/proc/sys/net/ipv4/ip_unprivileged_port_start", "w") as f:       # localhost:80 is a port like any other
        f.write("0")
    return fd


def sandbox_argv(h, base, fd, hosts, dns, tap):
    """This machine's system read-only, an empty home and /tmp, no processes of anyone, and no way to this machine's network or
    name service: names are looked up where the agent is."""
    a = [*sbsandbox.system_argv(h["host"], h["uid"]), "--cap-drop", "ALL", "--tmpfs", "/tmp", "--dir", h["home"], "--tmpfs", "/run/systemd",
         "--dir", "/run/treehouse-user", "--ro-bind", os.path.dirname(os.path.abspath(__file__)), "/run/treehouse-lib", "--tmpfs", "/etc"]
    for e in sorted(os.scandir("/etc"), key=lambda e: e.name):
        if e.name not in ("hosts", "resolv.conf"):
            a += ["--symlink", os.readlink(e.path), e.path] if e.is_symlink() else ["--ro-bind-try", e.path, e.path]
    a += ["--ro-bind-data", str(hosts), "/etc/hosts", "--ro-bind-data", str(dns), "/etc/resolv.conf"]
    if h["dir"]:
        a += ["--ro-bind", f"{base}/browser", h["dir"]]
    for i, f in enumerate(h["fonts"]):
        a += ["--ro-bind-try", f"{base}/fonts{i}", os.path.join(h["home"], f)]
    # the agent's own variables aren't here: other accounts can read a command line, and a proxy's address can hold a password
    env = {n: v for n, v in os.environ.items() if re.match(r"^(PATH|NIX_LD\w*|LD_LIBRARY_PATH|LOCALE_ARCHIVE|TZDIR)$", n)}
    env.update(HOME=h["home"], USER=h["user"], TMPDIR="/tmp", XDG_RUNTIME_DIR="/run/treehouse-user")
    a.append("--clearenv")
    for n, v in sorted(env.items()):
        a += ["--setenv", n, v]
    return [*a, "--chdir", "/tmp", "--", os.path.realpath(sys.executable), "-I", "-c",
            "import sys; sys.path.insert(0, '/run/treehouse-lib'); import sbbrowser; sbbrowser.run_there(*map(int, sys.argv[1:]))",
            str(fd), str(tap)]


def run_there(fd, tap):
    """Inside the sandbox: the browser, its network, and the frames to the agent's machine on stdin and stdout."""
    with os.fdopen(fd, "rb") as f:
        h = json.loads(f.read())
    os.makedirs(f"{BOX}/profile", mode=0o700, exist_ok=True)
    for x in h["files"]:
        put_file(x.encode("latin-1"))
    tap = fcntl.fcntl(tap, fcntl.F_DUPFD_CLOEXEC, 30)
    # the browser wants its pipes at 3 and 4: take those numbers before anything else does
    low = [*os.pipe(), *os.pipe()]
    ends = [fcntl.fcntl(x, fcntl.F_DUPFD_CLOEXEC, 20) for x in low]
    for x in low:
        os.close(x)
    for x in ends:
        with contextlib.suppress(OSError):
            fcntl.fcntl(x, fcntl.F_SETPIPE_SZ, 1 << 20)
    os.dup2(ends[0], 3)
    os.dup2(ends[3], 4)
    os.close(ends[0])
    os.close(ends[3])
    loop(Far(h, ends[1], ends[2], tap).go)


def family(pid):
    """This process and everything below it."""
    below = {}
    for p in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError, IndexError, ValueError), open(f"/proc/{p}/stat") as f:
            below.setdefault(int(f.read().rpartition(")")[2].split()[1]), []).append(int(p))
    out = [pid]
    for p in out:
        out += below.get(p, [])
    return out


class Far:
    def __init__(self, h, cmd, ans, tap):
        self.h, self.cmd_fd, self.ans_fd, self.tap = h, cmd, ans, tap
        self.n, self.up, self.servers, self.names, self.wet = 0, False, {}, {}, bytearray()
        self.p = subprocess.Popen([h["exe"], *h["args"]], pass_fds=(3, 4), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, bufsize=0, env=dict(os.environ, **h["env"]))
        os.close(3)
        os.close(4)
        os.write(cmd, json.dumps({"id": PROBE, "method": "Browser.getVersion"}).encode() + b"\0")

    async def go(self):
        inp = await pipe_in(0)
        self.m = Mux(inp, await pipe_out(1))
        await self.mirror(self.h["ports"])
        asyncio.get_running_loop().add_reader(self.tap, self.packets)
        self.cmd, self.ans = await pipe_out(self.cmd_fd, HOLD), await pipe_in(self.ans_fd)
        out = [asyncio.ensure_future(self.text(await pipe_in(f), kind)) for f, kind in ((self.p.stdout, b"O"), (self.p.stderr, b"E"))]
        # a lost agent's machine: only what is left here waits for it, so there is no hurry
        self.tasks = [asyncio.ensure_future(t) for t in (self.commands(), self.m.beat(lambda: os._exit(1), 60), self.watch())]
        await self.answers()
        rc = await asyncio.to_thread(self.p.wait)
        await asyncio.wait(out, timeout=1)
        self.stopped()
        self.m.send(b"X", 0, json.dumps({"rc": rc}).encode())
        await self.m.w.drain()
        await asyncio.sleep(20)       # the near side ends this
        os._exit(0)

    async def watch(self):
        """What the browser starts goes first when this machine runs out of memory: Chromium itself puts its pages lower. And
        whether one was stopped because of the group's own limit. Only the browser's own processes: in the sandbox there is
        nothing else to see, but without one (the tests) every program of the account would be marked."""
        while True:
            for p in family(self.p.pid):
                with contextlib.suppress(OSError, ValueError), open(f"/proc/{p}/oom_score_adj", "r+") as f:
                    if int(f.read()) < 900:
                        f.write("900")
            if self.stopped():
                return
            await asyncio.sleep(1)

    def stopped(self):
        """Tells the other side, once, when something here was stopped for memory."""
        with contextlib.suppress(OSError, IndexError):
            with open("/proc/self/cgroup") as f:
                group = "/sys/fs/cgroup" + f.read().split("::")[1].strip()
            with open(f"{group}/memory.events") as f:
                if re.search(r"^oom_kill [1-9]", f.read(), re.M) and not self.up:
                    self.up = True
                    self.m.send(b"M")
        return self.up

    async def text(self, r, kind):
        while b := await r.read(CHUNK):
            self.m.send(kind, 0, b)

    async def commands(self):
        """From the agent's machine. When that is gone, everything here ends."""
        try:
            while True:
                kind, sid, body = await self.m.next()
                if kind == b"C":
                    for d in re.findall(rf"{BOX}/down/\d+".encode(), body):
                        os.makedirs(d, exist_ok=True)
                    await self.m.hand(self.cmd, body)
                elif self.m.on(kind, sid, body):
                    pass
                elif kind == b"n":
                    self.wire_in(body)
                elif kind == b"L":
                    await self.mirror(json.loads(body))
                elif kind == b"F":
                    put_file(body)
        except (OSError, asyncio.IncompleteReadError):
            os._exit(1)

    async def answers(self):
        got = Messages()
        while b := await self.ans.read(1 << 20):
            out = []
            for m in got.add(b):
                if m.startswith(b'{"id":%d' % PROBE):
                    self.m.send(b"R")
                    continue
                if b".download" in m[:400]:       # its file goes ahead of the news that it finished
                    if out:
                        self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                        out = []
                    await self.download(json.loads(m))
                out.append(m)
            if out:
                self.m.send(b"C", 0, b"\0".join(out) + b"\0")
                await self.m.w.drain()

    async def download(self, d):
        p = d.get("params") or {}
        if str(d.get("method")).endswith(".downloadWillBegin"):
            self.names[p.get("guid")] = p.get("suggestedFilename") or ""
        elif p.get("state") == "completed":
            down = f"{BOX}/down"
            for i in sorted(os.listdir(down)) if os.path.isdir(down) else ():
                for n in {os.path.basename(p.get("filePath") or ""), p.get("guid"), self.names.get(p.get("guid"))} - {"", None}:
                    path = f"{down}/{i}/{n}"
                    if os.path.isfile(path):
                        with open(path, "rb") as f:
                            os.unlink(path)
                            first = True
                            while (b := f.read(4 << 20)) or first:
                                self.m.send(b"F", 0, json.dumps({"d": int(i), "n": n, "first": first}).encode() + b"\n" + b)
                                await self.m.w.drain()
                                first = False
                        return

    # the wire

    def packets(self):
        """From the browser's card to the agent's machine."""
        out = []
        with contextlib.suppress(BlockingIOError):
            for _ in range(32):
                if not (b := os.read(self.tap, 1 << 17)):
                    asyncio.get_running_loop().remove_reader(self.tap)
                    break
                out += [len(b).to_bytes(4, "big"), b]
        if out and self.m.w.transport.get_write_buffer_size() < NET_MAX:
            self.m.send(b"n", 0, b"".join(out))

    def wire_in(self, body):
        self.wet += body
        at = 0
        while len(self.wet) - at >= 4:
            n = int.from_bytes(self.wet[at:at + 4], "big")
            if len(self.wet) - at - 4 < n:
                break
            with contextlib.suppress(OSError):
                os.write(self.tap, self.wet[at + 4:at + 4 + n])
            at += 4 + n
        del self.wet[:at]

    # the agent's localhost

    async def mirror(self, ports):
        """Listen here on what listens there."""
        want = {tuple(x) for x in ports}
        for k in self.servers.keys() - want:
            self.servers.pop(k).close()
        for v, a, p in want - self.servers.keys():
            s = socket.socket(socket.AF_INET if v == 4 else socket.AF_INET6)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if v == 6:
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                s.bind((a, p))
                self.servers[v, a, p] = await asyncio.start_server(self.connected, sock=s, limit=CHUNK, backlog=1024)
            except OSError:
                s.close()

    async def connected(self, r, w):
        self.n += 1
        host, port = w.get_extra_info("sockname")[:2]
        self.m.send(b"s", self.n, json.dumps({"h": host, "p": port}).encode())
        self.m.join(self.n).start(r, w)


# ---------- the machine's places for browsers ----------

def setting(name):
    """One value from the settings file, the last one as everywhere (sbcommon.load_config, without loading it)."""
    v = ""
    with contextlib.suppress(OSError), open(CONF) as f:
        for ln in f:
            if ln.startswith(name + "="):
                v = ln.partition("=")[2].strip().strip("\"'")
    return v


def memory(path="/proc/meminfo"):
    """(all of it, what is available), in bytes."""
    with open(path) as f:
        m = {ln.split(":")[0]: int(ln.split()[1]) << 10 for ln in f if ln.startswith(("MemTotal", "MemAvailable"))}
    return m["MemTotal"], m["MemAvailable"]


def limit(cores, total):
    """How many browsers of other machines this one runs at a time, all accounts together: BROWSER_SLOTS, or half its cores,
    and never more than SHARE of its memory holds when each uses all it may."""
    v = setting("BROWSER_SLOTS")
    return min(int(v) if v.isdigit() else max(1, cores // 2), int(total * SHARE // MEMORY))


def room(running, load, cores, total, free):
    """Whether this machine has a quarter of its cores and of its memory left for its own work with one more browser. running:
    (age in seconds, bytes used) of each: the load and the memory of one that has just started don't show yet."""
    soon = TAKES * (1 + sum(age < 60 for age, _ in running))
    held = sum(max(0, (1 << 30) - used) for _, used in running) + (1 << 30)
    return load + soon <= cores - max(1, cores / 4) and free - held >= max(2 << 30, total / 4)


def places(group=GROUP):
    out = []
    with contextlib.suppress(OSError):
        for e in os.scandir(group):
            if e.name.endswith(".scope"):
                with contextlib.suppress(OSError), open(f"{e.path}/memory.current") as f:
                    out.append((time.time() - e.stat().st_mtime, int(f.read())))
    return out


def main_place():
    """As root, for one connection to PLACES (nix/parts/browsers.nix): moves the process that connected into a group of its own in
    browsers.slice, which every other work on the machine comes before, or says that there is no room. Nothing is read from
    it. An account can't put its processes into another group than its own by itself, and all accounts weigh the same."""
    s = socket.socket(fileno=0)
    pid, uid, _ = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    with own_lock(PLACES + ".lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now, cores, (total, free) = places(), os.cpu_count() or 1, memory()
        if len(now) >= limit(cores, total) or not room(now, os.getloadavg()[0], cores, total, free):
            s.sendall(FULL.encode())
            return
        if os.stat(f"/proc/{pid}").st_uid != uid:
            return
        name = f"browser-{uid}-{pid}.scope"
        props = {"PIDs": ("au", "1", str(pid)), "Slice": ("s", os.path.basename(GROUP)), "MemoryMax": ("t", str(MEMORY)),
                 "MemorySwapMax": ("t", "0"), "TasksMax": ("t", "2048"), "OOMPolicy": ("s", "continue"),
                 "CollectMode": ("s", "inactive-or-failed")}
        subprocess.run(["busctl", "call", "--quiet", "org.freedesktop.systemd1", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                        "StartTransientUnit", "ssa(sv)a(sa(sv))", name, "fail", str(len(props)),
                        *[x for k, v in props.items() for x in (k, *v)], "0"], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        for _ in range(200):
            with open(f"/proc/{pid}/cgroup") as f:
                if name in f.read():
                    s.sendall(b"ok")
                    return
            time.sleep(0.01)


# ---------- getting a machine ready ----------

def main_ready(key):
    """There, asked by prepare: what this machine has, and room for the copy. Browsers nobody used for a while go."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    base = os.path.join(home, KITS)
    os.makedirs(os.path.join(base, key), mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    for n in os.listdir(base):
        with contextlib.suppress(OSError):
            d, days = os.path.join(base, n), KIT_DAYS
            if not os.path.exists(os.path.join(d, "ready")):       # half a copy: nobody is still at it a day later
                days = 1
            old = time.time() - os.stat(os.path.join(d, "ready") if days > 1 else d).st_mtime > days * 86400
            if old and n != key and re.fullmatch(r"[0-9a-f]{16}", n):
                shutil.rmtree(d)
    disk = os.statvfs(home)
    print(json.dumps({"v": PROTO, "fonts": system_fonts(), "tools": all(map(shutil.which, ("bwrap", "rsync", "ip"))) and os.path.exists(PLACES),
                      "disk": disk.f_bavail / disk.f_blocks > 0.1}))


def main_echo():
    while b := os.read(0, 4096):
        os.write(1, b)


def link_ms(argv):
    """What three of four short round trips over ssh take at most. (The slowest ones say how busy this machine is.)"""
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
    return sorted(times[1:])[29]


def prepare(exe, name, dest, home):
    """The browser and the account's fonts on that machine, and whether it is worth using. The record to keep; "soon": what
    is wrong may be over in minutes."""
    k, argv = kit(exe, home), [*ssh(home), dest]
    r = subprocess.run([*argv, f"exec {shlex.quote(SERVE)} ready {k['key']}"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=60)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return k["key"], {"ok": False, "why": "it doesn't answer, or runs an older treehouse", "soon": True}
    if d.get("v") != PROTO or not d["tools"] or not d["disk"]:
        return k["key"], {"ok": False, "why": "its disk is nearly full" if not d.get("disk") else "it isn't set up for browsers"}
    if d["fonts"] != system_fonts():
        return k["key"], {"ok": False, "why": "its fonts aren't the same"}
    ms = link_ms(argv)
    if ms > RTT_MS:
        return k["key"], {"ok": False, "why": f"the link is slow ({ms:.0f} ms)", "soon": True}
    e = shlex.join(ssh(home, "c"))       # not on the connection that browsers use
    todo = [(k["dir"], "browser")] if k["dir"] else []
    todo += [(os.path.join(home, f), f"fonts{i}") for i, f in enumerate(k["fonts"])]
    for src, to in todo:
        subprocess.run(["rsync", "-aL", "--delete", f"--bwlimit={COPY_KBS}", "-e", e, src + "/", f"{dest}:{KITS}/{k['key']}/{to}/"], check=True,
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
                key, rec = kit(exe, home)["key"], {"ok": False, "why": str(e)[:200], "soon": True}
            now = time.time()
            rec.update(at=now, until=now + (AWAY_S if rec.pop("soon", False) else CHECK_S), system=os.path.realpath(SYSTEM),
                       browser=os.path.basename(os.path.dirname(os.path.dirname(exe))))
            store.update(lambda d, n=name, k=key, r=rec: d.setdefault("kits", {}).setdefault(n, {}).__setitem__(k, r))
            print(f"{name}: {json.dumps(rec)}")


def lines(home, now=None):
    """What `box route` says about browsers."""
    d, now, out = Store(home).read(), now or time.time(), []
    for m, ks in sorted((d.get("kits") or {}).items()):
        out += [f"  {m}: ready for {r['browser']}" if r.get("ok") else f"  {m}: not used for {r['browser']}: {r.get('why')}" for r in ks.values()]
    for m, a in sorted((d.get("away") or {}).items()):
        if now < a.get("until", 0):
            out.append(f"  {m}: not used for a few minutes: {a['why']}")
    for p, s in sorted((d.get("stay") or {}).items()):
        if now - s["at"] < STAY_S:
            out.append(f"  {os.path.basename(p)}: its browsers stay here: {s['why']}")
    return out
