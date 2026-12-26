"""The program behind `box screen` (lib/sbscreen.py): one private screen, everything on it, and who may touch it.

    python3 -I sbscreenhost.py READY_FD < settings.json

It starts an X server, a small window manager and a D-Bus of its own, runs the programs an agent asks for, and answers the
commands on a socket. Rules it keeps:
  - Private: an X key, the viewer socket and the command socket are only for this account (a 0700 folder under
    /run/user/UID); nothing listens on the network. X itself picks a free display number.
  - It stays in the agent's own control group, so the account's limits and the cleanup apply, and ends with the agent:
    it watches that process, and also ends IDLE_END after the last program on it closed. Every program it started, also
    ones that detached themselves, are its descendants (a subreaper) and end with it.
  - Its D-Bus and browser profile are its own. Many programs look for a running copy of themselves there and hand the work
    to that one, which may be on another agent's screen.
  - It costs nothing while nobody looks: no picture is made unless a command or a viewer asks.
  - A person who takes over has the keyboard and mouse alone; commands that press something are refused until they give it
    back (lib/sbscreenview.py is what they see).
Stdlib only.
"""

import asyncio
import ctypes
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sbscreenrfb as rfb  # noqa: E402
import sbscreenx as sx  # noqa: E402
from sbscreenrfb import ScreenError  # noqa: E402

IDLE_END = 600              # nothing runs on it and nobody uses it for this long: it ends
AWAY = 300                  # a person who took over and whose page is gone keeps the screen this long
KEY_GAP = 0.004             # between two typed characters: programs that look the keyboard layout up again keep up
TRACE_LINES = 12
FEW, PAINT = 6, 5           # a new window with no more colours than this may not be drawn yet: it gets this long
WM = """<?xml version="1.0"?>
<JWM>
  <WindowStyle><Font>Sans-10</Font><Width>3</Width><Height>24</Height><Corner>0</Corner>
    <Foreground>#d5d8dd</Foreground><Background>#3a3f47</Background><Outline>#23262b</Outline>
    <Active><Foreground>#ffffff</Foreground><Background>#1f5bd1</Background><Outline>#16409a</Outline></Active></WindowStyle>
  <TitleButtonOrder>wtx</TitleButtonOrder>
  <Desktops width="1" height="1"><Background type="solid">#59616d</Background></Desktops>
  <FocusModel>click</FocusModel><SnapMode distance="8">border</SnapMode>
  <MoveMode coordinates="off">opaque</MoveMode><ResizeMode coordinates="off">opaque</ResizeMode>
  <Key mask="A" key="Tab">nextstacked</Key><Key mask="A" key="F4">close</Key>
</JWM>
"""

libc = ctypes.CDLL(None, use_errno=True)


def end_with_parent():
    libc.prctl(1, signal.SIGTERM)       # PR_SET_PDEATHSIG: a killed host leaves no X server behind


def started_at(pid):
    """A process's start (ticks after boot), so a number used again isn't taken for it; None when it's gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read()
        return None if st[st.rindex(")") + 2] == "Z" else int(st[st.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def descendants(pid):
    kids = {}
    for n in os.listdir("/proc"):
        if n.isdigit():
            try:
                with open(f"/proc/{n}/stat") as f:
                    st = f.read()
                kids.setdefault(int(st[st.rindex(")") + 2:].split()[1]), []).append(int(n))
            except (OSError, ValueError, IndexError):
                continue
    out, todo = [], [pid]
    while todo:
        more = kids.get(todo.pop(), [])
        out += more
        todo += more
    return out


class Host:
    def __init__(self, s):
        self.s, self.dir, self.files = s, s["dir"], s["files"]
        self.w, self.h = s["size"]
        self.exits = {}             # pid -> how it ended
        self.apps = {}              # pid -> {"cmd", "log"}
        self.infra = {}             # pid -> its name: the screen's own parts
        self.input = asyncio.Lock()
        self.child = asyncio.Event()
        self.ended = asyncio.Event()
        self.why = ""
        self.display = None
        self.used = time.monotonic()
        self.last_shot = None
        self.shots = 0
        self.person = None          # the viewer (its token) that has taken over
        self.person_seen = 0.0      # when its page was last connected
        self.free = asyncio.Event()
        self.free.set()
        self.view = None

    def path(self, name):
        return os.path.join(self.dir, name)

    # ---------- starting and ending ----------

    def spawn(self, name, cmd, **kw):
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, preexec_fn=end_with_parent, start_new_session=True, **kw)
        p.returncode = 0            # collected in reap(), never by Popen
        self.infra[p.pid] = name
        return p.pid

    def reap(self):
        while True:
            try:
                pid, st = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if not pid:
                break
            if pid in self.apps:
                self.exits[pid] = os.waitstatus_to_exitcode(st)
            elif self.infra.pop(pid, "") == "X server" and self.display:
                self.end("its X server stopped")
        self.child.set()

    def end(self, why):
        self.why = self.why or why
        self.ended.set()

    async def start(self):
        s = self.s
        libc.prctl(36, 1, 0, 0, 0)      # PR_SET_CHILD_SUBREAPER: programs that detach stay ours
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGCHLD, self.reap)
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, self.end, "it was told to end")
        if s.get("owner"):
            pid, began = s["owner"]
            try:
                fd = os.pidfd_open(pid)
            except OSError:
                raise ScreenError("the program that asked for this screen has already ended") from None
            if started_at(pid) != began:
                raise ScreenError("the program that asked for this screen has already ended")
            loop.add_reader(fd, self.end, "the agent session that opened it ended")
        self.key = sx.write_key(self.path("xauth"))
        log = open(os.path.join(self.files, "screen.log"), "ab", buffering=0)
        await self.start_x(log)
        self.env = {"DISPLAY": f":{self.display}", "XAUTHORITY": self.path("xauth"), "TREEHOUSE_SCREEN": s["id"],
                    "XDG_SESSION_TYPE": "x11", "GDK_BACKEND": "x11", "QT_QPA_PLATFORM": "xcb", "SDL_VIDEODRIVER": "x11",
                    "ELECTRON_OZONE_PLATFORM_HINT": "x11",
                    # no graphics card on a private screen: WebKitGTK (Tauri) shows an empty window without this
                    "WEBKIT_DISABLE_DMABUF_RENDERER": "1",
                    "NO_AT_BRIDGE": "1", "GTK_A11Y": "none",
                    # one browser profile for each screen
                    "CHROME_USER_DATA_DIR": os.path.join(self.files, "chromium"),
                    "XRE_PROFILE_PATH": os.path.join(self.files, "firefox")}
        os.makedirs(os.path.join(self.files, "firefox"), mode=0o700, exist_ok=True)
        base = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
        if s.get("dbus"):
            r, w = os.pipe()
            self.spawn("D-Bus", [s["dbus"], "--session", "--nofork", "--nopidfile", f"--print-address={w}",
                                 f"--address=unix:path={self.path('bus')}"], pass_fds=(w,), stdout=log, stderr=log,
                       env={**base, **self.env})
            os.close(w)
            if (await self.first_line(r, 10)).startswith("unix:"):
                self.env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={self.path('bus')}"
        # without one of its own a program gets none, rather than the account's: that one is shared with other screens
        self.env.setdefault("DBUS_SESSION_BUS_ADDRESS", "disabled:")
        with open(self.path("jwm.xml"), "w") as f:
            f.write(WM)
        self.spawn("window manager", [s["jwm"], "-f", self.path("jwm.xml")], stdout=log, stderr=log, env={**base, **self.env})
        self.rfb = await rfb.Rfb().open(self.path("view.sock"))
        self.rfb.pointer(self.w - 1, self.h - 1)    # out of the way of the first window
        until, ready = time.monotonic() + 15, False
        while not ready and time.monotonic() < until:       # the window manager says itself when it has taken the screen
            try:
                with sx.X11(self.display, self.key) as x:
                    ready = bool(x.numbers(x.root, "_NET_SUPPORTING_WM_CHECK"))
            except sx.XError:       # busy
                pass
            await asyncio.sleep(0.03)
        if not ready:
            raise ScreenError("its window manager didn't start" + self.tail(os.path.join(self.files, "screen.log")))
        await asyncio.start_unix_server(self.client, self.path("ctl.sock"), limit=8 << 20)
        os.chmod(self.path("ctl.sock"), 0o600)
        info = {"id": s["id"], "name": s["name"], "pid": os.getpid(), "start": started_at(os.getpid()),
                "owner": s.get("owner"), "display": self.display, "size": [self.w, self.h], "files": self.files,
                "began": int(time.time())}
        with open(self.path("info.tmp"), "w") as f:
            json.dump(info, f)
        os.rename(self.path("info.tmp"), self.path("info.json"))

    async def start_x(self, log):
        """An X server on a free display number. Not X's own choice (-displayfd): that turns its lock file off, and a second
        screen of the same account then takes the first one's number and socket away. A number counts as ours only when the
        server there takes our key."""
        for n in [*range(20, 99), *range(100, 1000)]:       # below: real displays and ssh -X; 99: xvfb-run
            if os.path.exists(f"/tmp/.X{n}-lock") or os.path.exists(f"/tmp/.X11-unix/X{n}"):
                continue
            pid = self.spawn("X server", [
                self.s["xvnc"], f":{n}", "-auth", self.path("xauth"), "-nolisten", "tcp", "-nolisten", "local", "-noreset",
                "-geometry", f"{self.w}x{self.h}", "-depth", "24", "-rfbport", "-1", "-rfbunixpath", self.path("view.sock"),
                "-rfbunixmode", "0600", "-SecurityTypes", "None", "-AlwaysShared", "-AcceptSetDesktopSize=0",
                "-SendCutText=0", "-AcceptCutText=0", "-FrameRate", "30", "-desktop", "screen", "-s", "0", "-dpms"],
                stdout=log, stderr=log)
            until = time.monotonic() + 15
            while pid in self.infra and time.monotonic() < until:
                try:
                    sx.X11(n, self.key).close()
                    self.display = n
                    return
                except sx.XError:
                    await asyncio.sleep(0.03)
            if pid in self.infra:
                raise ScreenError("its X server didn't answer" + self.tail(os.path.join(self.files, "screen.log")))
            if not os.path.exists(f"/tmp/.X{n}-lock"):      # it ended for another reason than the number being taken
                break
        raise ScreenError("its X server didn't start" + self.tail(os.path.join(self.files, "screen.log")))

    async def first_line(self, fd, timeout):
        """The first line a program writes to a pipe, or what there is after timeout."""
        rd = asyncio.StreamReader()
        tr, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(rd), os.fdopen(fd, "rb"))
        try:
            return (await asyncio.wait_for(rd.readline(), timeout)).decode("ascii", "replace")
        except asyncio.TimeoutError:
            return ""
        finally:
            tr.close()

    def tail(self, path):
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 4096))
                lines = f.read().decode("utf-8", "replace").strip().splitlines()[-TRACE_LINES:]
        except OSError:
            lines = []
        return ":\n  " + "\n  ".join(lines) if lines else ""

    async def watch(self):
        """Ends the screen nobody uses any more. Looks once a minute; everything else waits for something to happen."""
        while not self.ended.is_set():
            try:
                await asyncio.wait_for(self.ended.wait(), 60)
            except asyncio.TimeoutError:
                pass
            now = time.monotonic()
            if self.person and self.view and not self.view.connected(self.person) and now - self.person_seen > AWAY:
                self.give_back()
            if self.running() or self.person or self.view and self.view.watching():
                self.used = now
            elif now - self.used > IDLE_END:
                self.end("nothing ran on it any more")

    def running(self, helpers=False):
        """Programs on the screen now, without its own parts; helpers: with what those started (D-Bus services) too."""
        own = set(self.infra)
        if not helpers:
            own |= {d for p in self.infra for d in descendants(p)}
        return [p for p in descendants(os.getpid()) if p not in own]

    async def close(self):
        """Programs first, asked nicely, then the screen."""
        if self.view:
            self.view.close()
        for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 1)):
            left = self.running(helpers=True)
            for p in left:
                try:
                    os.kill(p, sig)
                except OSError:
                    pass
            until = time.monotonic() + wait
            while left and time.monotonic() < until:
                await asyncio.sleep(0.05)
                self.reap()
                left = self.running(helpers=True)
            if not left:
                break
        for p in list(self.infra):
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        for _ in range(40):             # X removes its lock and socket in /tmp itself
            self.reap()
            if not self.infra:
                break
            await asyncio.sleep(0.05)
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.files, ignore_errors=True)

    # ---------- who has the keyboard and mouse ----------

    def take_over(self, who):
        self.rfb.let_go()
        self.person, self.person_seen = who, time.monotonic()
        self.free.clear()
        if self.view:
            self.view.tell_all()

    def give_back(self):
        self.person = None
        self.used = time.monotonic()
        self.free.set()
        if self.view:
            self.view.tell_all()

    def mine(self, done=""):
        if self.person:
            away = "" if not self.view or self.view.connected(self.person) else " (their page is closed right now)"
            raise ScreenError(f"paused: a person has taken over this screen{away}. {done}Wait until they give it back: "
                              "box screen wait")

    # ---------- commands ----------

    async def client(self, r, w):
        try:
            cred = w.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", cred)[1] != os.getuid():
                return
            q = json.loads(await asyncio.wait_for(r.readline(), 10))
            self.used = time.monotonic()
            op = getattr(self, "do_" + str(q.get("op")), None)
            try:
                a = await op(q) if op else {"error": "this screen was started by another version: box screen stop, then start again"}
            except (ScreenError, sx.XError) as e:
                a = {"error": str(e)}
                if self.person:
                    a["paused"] = True
            except OSError as e:
                a = {"error": f"{e.strerror or e}" + (f": {e.filename}" if e.filename else "")}
            self.used = time.monotonic()
            w.write(json.dumps(a).encode() + b"\n")
            await w.drain()
        except (ValueError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            w.close()

    async def windows(self):
        def ask():
            with sx.X11(self.display, self.key) as x:
                return x.windows()
        return await asyncio.to_thread(ask)

    async def do_run(self, q):
        """Start a program and wait until it shows a window: a process that runs is not yet something to look at."""
        self.mine()             # a new window would take the keyboard away from the person
        before, had = {w["id"] for w in await self.windows()}, set(self.running())
        n = len(self.apps) + 1
        log = os.path.join(self.files, f"program-{n}.log")
        env = {k: v for k, v in q["env"].items() if k != "WAYLAND_DISPLAY"}
        env.update(self.env)
        if q.get("own_settings"):
            for k in ("CONFIG", "DATA", "STATE", "CACHE"):
                env[f"XDG_{k}_HOME"] = d = os.path.join(self.files, "settings", k.lower())
                os.makedirs(d, mode=0o700, exist_ok=True)
        with open(log, "ab", buffering=0) as f:
            os.chmod(log, 0o600)
            try:
                p = subprocess.Popen(q["cmd"], cwd=q["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=f,
                                     start_new_session=True, umask=q.get("umask", 0o077))
            except FileNotFoundError:
                raise ScreenError(f"there's no program called {q['cmd'][0]} here") from None
        p.returncode = 0
        self.apps[p.pid] = {"cmd": q["cmd"][:4], "log": log}
        until, gone, out = time.monotonic() + q["wait"], None, {"pid": p.pid, "log": log}
        while True:
            self.child.clear()
            now = await self.windows()
            new = [w for w in now if w["id"] not in before]
            if new:
                shown, colours = time.monotonic(), 0
                while True:         # a window is there before the program has drawn anything in it
                    w, _, px, _ = await self.rfb.picture()
                    new = [x for x in await self.windows() if x["id"] not in before] or new
                    colours = max(self.colours(w, px, x) for x in new)
                    if colours > FEW or time.monotonic() - max(shown, self.rfb.changed if colours > 1 else 0) > (
                            1.5 if colours > 1 else PAINT):
                        break
                return dict(out, started=True, empty=colours <= 1, windows=new)
            if p.pid in self.exits:
                # many programs start through a launcher that ends at once: what it started counts
                gone = None if set(self.running()) - had else gone or time.monotonic()
                if self.exits[p.pid] or gone and time.monotonic() - gone > 3:
                    break       # it failed, or handed over to a program that was open already
            if time.monotonic() >= until:
                break
            try:
                await asyncio.wait_for(self.child.wait(), 0.15)
            except asyncio.TimeoutError:
                pass
        code = self.exits.get(p.pid)
        if code == 0 and set(self.running()) - had:
            code = None         # the launcher ended, the program runs
        return dict(out, started=False, exited=code, windows=now, output=self.tail(log).lstrip(":\n") if code else "")

    async def do_shot(self, q):
        box = None
        if q.get("window"):
            win = next((w for w in await self.windows() if w["id"] == q["window"]), None)
            if not win:
                raise ScreenError(f"there's no window {q['window']} on this screen now: box screen windows")
            box = [win["x"], win["y"], win["w"], win["h"]]
        w, h, px, settled = await self.rfb.picture(longest=q.get("longest", 2.5))
        age = time.monotonic() - self.rfb.pressed if self.rfb.pressed else None
        # about the whole screen, so a cut-out isn't called old because something else moved
        changed = self.compare(w, px)
        if q.get("region"):
            box = q["region"]
        if box:
            x, y = max(0, box[0]), max(0, box[1])
            cw, ch = min(box[0] + box[2], w) - x, min(box[1] + box[3], h) - y
            if cw <= 0 or ch <= 0:
                raise ScreenError("that part is outside the screen")
            px, at = rfb.crop(w, px, (x, y, cw, ch)), [x, y]
            w, h = cw, ch
        else:
            at = [0, 0]
        data = await asyncio.to_thread(rfb.png, w, h, px)
        self.shots += 1
        path = q.get("path") or os.path.join(q["folder"], f"{self.s['id']}-{self.shots:04d}.png")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return {"path": path, "size": [w, h], "at": at, "taken": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "settled": settled,
                "changed": changed, "since_input": None if age is None else round(age, 2)}

    def colours(self, w, px, win):
        """How many different colours a window shows, leaving out the spot around the mouse pointer."""
        view, seen = memoryview(px).cast("I"), set()
        near = self.rfb.near_pointer()
        x1, x2 = max(0, win["x"]), min(w, win["x"] + win["w"])
        for y in range(max(0, win["y"]), min(len(view) // w, win["y"] + win["h"])):
            row, at = view[y * w:(y + 1) * w], x1
            for a, b, c, d in sorted(near):
                if b <= y < b + d:
                    seen.update(row[at:max(at, a)])
                    at = max(at, a + c)
            seen.update(row[at:x2])
        return len(seen)

    def compare(self, w, px):
        """Is this picture different from the last one? None for the first, "pointer" when only the spot around the mouse
        pointer is: that may be the pointer itself, or something small it pressed."""
        near = self.rfb.near_pointer()
        last, self.last_shot = self.last_shot, (px, near)
        if not last or len(last[0]) != len(px):
            return None if not last else True
        if last[0] == px:
            return False
        a, b, h = bytearray(last[0]), bytearray(px), len(px) // 4 // w
        for x, y, bw, bh in last[1] + near:
            x1, x2 = max(0, x), min(w, x + bw)
            for r in range(max(0, y), min(h, y + bh)):
                a[(r * w + x1) * 4:(r * w + x2) * 4] = b[(r * w + x1) * 4:(r * w + x2) * 4] = bytes((x2 - x1) * 4)
        return True if a != b else "pointer"

    async def do_windows(self, q):
        for act in ("focus", "close", "fill"):
            if q.get(act):
                self.mine()
                if q[act] not in {w["id"] for w in await self.windows()}:
                    raise ScreenError(f"there's no window {q[act]} on this screen now: box screen windows")

                def tell(act=act):
                    with sx.X11(self.display, self.key) as x:
                        getattr(x, {"close": "ask_close"}.get(act, act))(int(q[act], 16))
                await asyncio.to_thread(tell)
                await asyncio.sleep(0.2)
        return {"windows": await self.windows()}

    def spot(self, x, y):
        if not (0 <= x < self.rfb.w and 0 <= y < self.rfb.h):
            raise ScreenError(f"{x},{y} is outside the screen, which is {self.rfb.w}x{self.rfb.h}")
        return x, y

    async def flush(self):
        await self.rfb.wr.drain()

    async def do_click(self, q):
        async with self.input:
            self.mine()
            x, y = self.spot(q["x"], q["y"])
            b, mods = rfb.BUTTONS[q.get("button", "left")], [rfb.MODS[m] for m in q.get("hold", [])]
            self.rfb.pointer(x, y)
            await asyncio.sleep(0.03)       # the program sees the mouse arrive first (menus, hover)
            for m in mods:
                self.rfb.key(m, True)
            for _ in range(q.get("times", 1)):
                self.rfb.pointer(x, y, b)
                await asyncio.sleep(0.03)
                self.rfb.pointer(x, y)
                await asyncio.sleep(0.05)
            for m in reversed(mods):
                self.rfb.key(m, False)
            await self.flush()
            return {"at": [x, y]}

    async def do_move(self, q):
        async with self.input:
            self.mine()
            self.rfb.pointer(*self.spot(q["x"], q["y"]))
            await self.flush()
            return {"at": [q["x"], q["y"]]}

    async def do_scroll(self, q):
        async with self.input:
            self.mine()
            x, y = self.spot(q["x"], q["y"])
            for _ in range(min(abs(q["steps"]), 200)):
                self.rfb.pointer(x, y, rfb.WHEEL_DOWN if q["steps"] > 0 else rfb.WHEEL_UP)
                self.rfb.pointer(x, y)
                await asyncio.sleep(0.01)
            await self.flush()
            return {"at": [x, y]}

    async def do_drag(self, q):
        """Press, then move in small steps at a hand's pace: one jump is no drag to a window manager or a web page."""
        async with self.input:
            self.mine()
            (x1, y1), (x2, y2) = self.spot(*q["from"]), self.spot(*q["to"])
            self.rfb.pointer(x1, y1)
            await asyncio.sleep(0.05)
            self.rfb.pointer(x1, y1, rfb.LEFT)
            await asyncio.sleep(0.1)
            far = max(abs(x2 - x1), abs(y2 - y1))
            steps = min(max(12, far // 8), 120)
            for i in range(1, steps + 1):
                if self.person:
                    self.mine("The drag was cut off. ")
                self.rfb.pointer(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps, rfb.LEFT)
                await asyncio.sleep(0.012)
            await asyncio.sleep(0.12)       # rest on the target: drop zones react to a mouse that stays
            self.rfb.pointer(x2, y2)
            await self.flush()
            return {"from": [x1, y1], "to": [x2, y2]}

    async def do_type(self, q):
        text = q["text"].replace("\r\n", "\n")
        syms = [rfb.keysym(c) for c in text]        # all or nothing: a character that can't be typed stops it before the first
        async with self.input:
            self.mine()
            for i, sym in enumerate(syms):
                if self.person:
                    self.mine(f"{i} of {len(syms)} characters were typed. ")
                self.rfb.key(sym, True)
                self.rfb.key(sym, False)
                await self.flush()
                await asyncio.sleep(KEY_GAP)
            return {"typed": len(syms)}

    async def do_key(self, q):
        combos = [rfb.combo(k) for k in q["keys"]]
        async with self.input:
            for mods, sym in combos:
                self.mine()
                for m in mods:
                    self.rfb.key(m, True)
                self.rfb.key(sym, True)
                await asyncio.sleep(0.02)
                self.rfb.key(sym, False)
                for m in reversed(mods):
                    self.rfb.key(m, False)
                await self.flush()
                await asyncio.sleep(0.02)
            return {"pressed": q["keys"]}

    async def do_status(self, q):
        return {"id": self.s["id"], "name": self.s["name"], "size": [self.rfb.w, self.rfb.h], "display": f":{self.display}",
                "control": "person" if self.person else "agent", "watching": self.view.watching() if self.view else 0,
                "windows": await self.windows(),
                "memory_mb": sum(self.memory(p) for p in [os.getpid(), *descendants(os.getpid())]) // 1024}

    @staticmethod
    def memory(pid):
        """What a process really uses, in kB: its share of what it has in common with others counted once (PSS)."""
        try:
            with open(f"/proc/{pid}/smaps_rollup") as f:
                return next((int(ln.split()[1]) for ln in f if ln.startswith("Pss:")), 0)
        except (OSError, ValueError):
            return 0

    async def do_env(self, q):
        return {"env": self.env}

    async def do_wait(self, q):
        """Until the person gives the screen back."""
        had = bool(self.person)
        try:
            await asyncio.wait_for(self.free.wait(), q["seconds"])
        except asyncio.TimeoutError:
            return {"control": "person", "waited": True}
        return {"control": "agent", "waited": had}

    async def do_view(self, q):
        if not self.view:
            import sbscreenview
            self.view = sbscreenview.View(self)
        return await self.view.link(q.get("address"), q.get("ports"))

    async def do_stop(self, q):
        self.mine()             # it ends with the agent session anyway
        asyncio.get_running_loop().call_later(0.05, self.end, "it was stopped")
        return {"stopped": self.s["id"]}


async def main(ready):
    settings = json.loads(sys.stdin.read())
    os.umask(0o077)
    h = Host(settings)

    def say(text):
        os.write(ready, text.encode() + b"\n")
        os.close(ready)
    try:
        await h.start()
    except (ScreenError, sx.XError, OSError) as e:
        # everything the X server and the others said goes with the message: the folder is about to be deleted
        say(json.dumps({"error": str(e)}))
        await h.close()
        return
    say(json.dumps({"ok": True}))
    w = asyncio.ensure_future(h.watch())
    await h.ended.wait()
    await w
    await h.close()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
