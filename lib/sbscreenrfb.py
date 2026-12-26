"""Talking to a private screen (lib/sbscreenhost.py): its picture and its input, over the X server's own viewer socket
(the RFB protocol, RFC 6143), plus keys by name and pictures as PNG. Stdlib only.

One connection does both, in order: whatever was pressed before a picture was asked for has reached the screen before the
picture is made.
"""

import asyncio
import struct
import time
import zlib

RAW, COPY, RESIZED = 0, 1, -223
MAX_SIDE = 8192
POINTER = 32                # the pointer's picture is at most this far around its position
QUIET, SLOW = 0.4, 1.5      # still for this long is done; a program gets this long to react to a key or a click at all
LEFT, MIDDLE, RIGHT, WHEEL_UP, WHEEL_DOWN = 1, 2, 4, 8, 16
BUTTONS = {"left": LEFT, "middle": MIDDLE, "right": RIGHT}

# X's names for keys that aren't a character (keysymdef.h), with the names people and browsers use
KEYS = {"backspace": 0xff08, "tab": 0xff09, "return": 0xff0d, "enter": 0xff0d, "escape": 0xff1b, "esc": 0xff1b,
        "delete": 0xffff, "del": 0xffff, "insert": 0xff63, "home": 0xff50, "end": 0xff57, "pageup": 0xff55,
        "pagedown": 0xff56, "left": 0xff51, "up": 0xff52, "right": 0xff53, "down": 0xff54, "arrowleft": 0xff51,
        "arrowup": 0xff52, "arrowright": 0xff53, "arrowdown": 0xff54, "menu": 0xff67, "print": 0xff61, "pause": 0xff13,
        "space": 0x20, "plus": 0x2b, "minus": 0x2d, **{f"f{n}": 0xffbd + n for n in range(1, 25)}}
MODS = {"ctrl": 0xffe3, "control": 0xffe3, "shift": 0xffe1, "alt": 0xffe9, "super": 0xffeb, "meta": 0xffeb, "cmd": 0xffeb,
        "win": 0xffeb}
SHIFT, ALT = 0xffe1, 0xffe9
# what a US keyboard gives for shift+KEY: the X server is told the character, so shift+1 has to say "!"
SHIFTED = dict(zip("`1234567890-=[]\\;',./", '~!@#$%^&*()_+{}|:"<>?'))


class ScreenError(Exception):
    """A message for whoever ran the command."""


def keysym(ch):
    """The X key symbol of one character. A line break is Return and a tab is Tab, as a person would press."""
    if ch in "\n\r":
        return KEYS["return"]
    if ch == "\t":
        return KEYS["tab"]
    n = ord(ch)
    if n < 0x20 or 0x7f <= n < 0xa0 or 0xd800 <= n < 0xe000:
        raise ScreenError(f"can't type the character U+{n:04X}: it isn't on any keyboard")
    return n if n < 0x100 else 0x01000000 + n


def combo(text):
    """'ctrl+shift+t' -> ([modifier symbols], key symbol). A lone modifier is a key of its own."""
    parts = [p.strip() for p in text.split("+")]
    if text.endswith("++") or text == "+":   # ctrl++ is ctrl and the plus key
        parts = [p for p in parts if p] + ["+"]
    if not all(parts):
        raise ScreenError(f"{text!r} isn't a key: write it like Return, F5 or ctrl+shift+t")
    mods = []
    for p in parts[:-1]:
        if p.lower() not in MODS:
            raise ScreenError(f"{p!r} isn't a key to hold: ctrl, shift, alt or super")
        mods.append(MODS[p.lower()])
    k = parts[-1]
    if k.lower() in MODS and len(k) > 1:
        return mods, MODS[k.lower()]
    if len(k) == 1:
        if mods and SHIFT not in mods:
            k = k.lower()      # ctrl+A is ctrl and the A key, not ctrl+shift+a
        elif SHIFT in mods:
            k = SHIFTED.get(k, k.upper())
        return mods, keysym(k)
    if k.lower() not in KEYS:
        raise ScreenError(f"there's no key called {k!r}. Names: Return, Tab, Escape, BackSpace, Delete, Home, End, PageUp, "
                          "PageDown, Left, Right, Up, Down, Space, F1 to F24, or one character")
    return mods, KEYS[k.lower()]


def png(w, h, rgbx):
    """A picture as PNG from 4 bytes a pixel (red, green, blue, unused)."""
    rgb = bytearray(w * h * 3)
    for c in range(3):
        rgb[c::3] = rgbx[c::4]
    row = w * 3
    lines = b"".join(b"\0" + rgb[y * row:(y + 1) * row] for y in range(h))

    def part(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + part(b"IDAT", zlib.compress(lines, 6)) + part(b"IEND", b""))


def crop(w, rgbx, box):
    x, y, cw, ch = box
    return b"".join(rgbx[((y + r) * w + x) * 4:((y + r) * w + x + cw) * 4] for r in range(ch))


class Rfb:
    """One connection to the X server's viewer socket. `on_update([(x, y, w, h, kind, data)])` gets what changed (viewers);
    without it the picture is kept here (`fb`), for `picture`."""

    def __init__(self, on_update=None):
        self.on_update = on_update
        self.w = self.h = 0
        self.fb = None
        self.changed = 0.0          # when a pixel last really changed (monotonic)
        self.reacted = 0.0          # the same, not counting the mouse pointer's own picture
        self.updates = asyncio.Condition()
        self.count = 0              # updates seen
        self.full = 0               # of those, the ones that carried the whole screen
        self.closed = False
        self.held = set()           # keys down now
        self.buttons, self.at, self.was = 0, (0, 0), (0, 0)     # pointer: now, and before it last moved
        self.pressed = 0.0          # when a key or the mouse was last used (monotonic)
        self._task = None

    async def open(self, path):
        self.r, self.wr = await asyncio.open_unix_connection(path, limit=1 << 20)
        ver = await self.r.readexactly(12)
        if not ver.startswith(b"RFB 003."):
            raise ScreenError("the screen's X server answered in a way this command doesn't know")
        self.wr.write(b"RFB 003.008\n")
        kinds = await self.r.readexactly((await self.r.readexactly(1))[0])
        if 1 not in kinds:
            raise ScreenError("the screen's X server refused the connection")
        self.wr.write(b"\x01")
        if struct.unpack(">I", await self.r.readexactly(4))[0]:
            raise ScreenError("the screen's X server refused the connection")
        self.wr.write(b"\x01")      # shared: next to other viewers
        self.w, self.h = struct.unpack(">HH", await self.r.readexactly(4))
        await self.r.readexactly(16)
        await self.r.readexactly(struct.unpack(">I", await self.r.readexactly(4))[0])
        # 4 bytes a pixel in the order PNG and a web page's canvas want them
        self.wr.write(struct.pack(">BxxxBBBBHHHBBBxxx", 0, 32, 24, 0, 1, 255, 255, 255, 0, 8, 16))
        enc = [COPY, RAW, RESIZED] if self.on_update else [RAW, RESIZED]
        self.wr.write(struct.pack(f">BxH{len(enc)}i", 2, len(enc), *enc))
        self.fb = None if self.on_update else bytearray(self.w * self.h * 4)
        self._task = asyncio.ensure_future(self._read())
        return self

    def close(self):
        self.closed = True
        if self._task:
            self._task.cancel()
        try:
            self.wr.close()
        except (AttributeError, RuntimeError):
            pass

    def ask(self, fresh=False):
        """Ask for the next change, or (fresh) for the whole screen as it is now."""
        self.wr.write(struct.pack(">BBHHHH", 3, 0 if fresh else 1, 0, 0, self.w, self.h))

    async def _read(self):
        try:
            while True:
                kind = (await self.r.readexactly(1))[0]
                if kind == 0:
                    await self._update()
                elif kind == 1:
                    n = struct.unpack(">xHH", await self.r.readexactly(5))[1]
                    await self.r.readexactly(n * 6)
                elif kind == 3:
                    n = struct.unpack(">xxxi", await self.r.readexactly(7))[0]
                    await self.r.readexactly(abs(n))    # the screen's clipboard: not used
                elif kind != 2:     # 2: the bell
                    raise ScreenError(f"unknown message {kind} from the X server")
        except (asyncio.IncompleteReadError, ConnectionError, ScreenError, struct.error):
            pass
        finally:
            self.closed = True
            async with self.updates:
                self.updates.notify_all()

    async def _update(self):
        rects = struct.unpack(">xH", await self.r.readexactly(3))[0]
        area, pieces = 0, []
        for _ in range(rects):
            x, y, w, h, enc = struct.unpack(">HHHHi", await self.r.readexactly(12))
            if enc == RESIZED:
                if not 0 < w <= MAX_SIDE or not 0 < h <= MAX_SIDE:
                    raise ScreenError("impossible screen size")
                self.w, self.h, self.changed = w, h, time.monotonic()
                if self.fb is not None:
                    self.fb = bytearray(w * h * 4)
                pieces.append((0, 0, w, h, RESIZED, b""))
                continue
            if x + w > self.w or y + h > self.h:
                raise ScreenError("a piece outside the screen")
            data = await self.r.readexactly(4 if enc == COPY else w * h * 4)
            area += w * h
            if self.on_update:
                pieces.append((x, y, w, h, enc, data))
            else:
                self._put(x, y, w, h, data)
        if self.on_update:
            await self.on_update(pieces)
        self.count += 1
        self.full += area >= self.w * self.h
        async with self.updates:
            self.updates.notify_all()

    def _put(self, x, y, w, h, data):
        fb, row, diff = self.fb, w * 4, False
        if x == 0 and w == self.w:
            a = y * row
            diff = fb[a:a + len(data)] != data
            fb[a:a + len(data)] = data
        else:
            for r in range(h):
                a, line = ((y + r) * self.w + x) * 4, data[r * row:(r + 1) * row]
                diff = diff or fb[a:a + row] != line
                fb[a:a + row] = line
        if diff:
            self.changed = time.monotonic()
            if not any(a <= x and b <= y and x + w <= a + c and y + h <= b + d for a, b, c, d in self.near_pointer()):
                self.reacted = self.changed

    def near_pointer(self):
        """Where the pointer's picture is and was: [(x, y, w, h)]."""
        return [(x - POINTER, y - POINTER, 2 * POINTER, 2 * POINTER) for x, y in {self.at, self.was}]

    async def _wait(self, test, timeout):
        """Until test() is true; False when it took longer than timeout or the screen went away."""
        async def until():
            async with self.updates:
                await self.updates.wait_for(lambda: test() or self.closed)
        try:
            await asyncio.wait_for(until(), max(0.001, timeout))
        except asyncio.TimeoutError:
            return False
        return test()

    async def picture(self, longest=2.5, timeout=8):
        """(w, h, pixels, settled): the screen now, once it reacted to the last key or click and stood still again, or after
        `longest` (settled is False then). Taken at once, it would show the screen from before as the new one."""
        began = time.monotonic()
        n = self.full
        self.ask(fresh=True)        # up to date first; anything that changed since the last picture may still be moving
        await self.wr.drain()
        if not await self._wait(lambda: self.full > n, timeout):
            raise ScreenError("the screen didn't answer")
        settled = False
        while True:
            now = time.monotonic()
            due = max(self.changed + QUIET, self.pressed + (QUIET if self.reacted > self.pressed else SLOW))
            if now >= due:
                settled = True
                break
            if now - began >= longest:
                break
            c = self.count
            self.ask()
            await self.wr.drain()
            await self._wait(lambda: self.count > c, min(due, began + longest) - now)
        n = self.full
        self.ask(fresh=True)
        await self.wr.drain()
        if not await self._wait(lambda: self.full > n, timeout):
            raise ScreenError("the screen didn't answer")
        return self.w, self.h, bytes(self.fb), settled

    # ---------- input ----------

    def key(self, sym, down):
        self.wr.write(struct.pack(">BBxxI", 4, 1 if down else 0, sym))
        (self.held.add if down else self.held.discard)(sym)
        self.pressed = time.monotonic()

    def pointer(self, x, y, buttons=0):
        x, y = min(max(0, int(x)), self.w - 1), min(max(0, int(y)), self.h - 1)
        self.wr.write(struct.pack(">BBHH", 5, buttons, x, y))
        self.was = self.at if (x, y) != self.at else self.was
        self.buttons, self.at = buttons, (x, y)
        self.pressed = time.monotonic()

    def let_go(self):
        """Nothing stays pressed when whoever had the keyboard and mouse stops."""
        for sym in list(self.held):
            self.key(sym, False)
        if self.buttons:
            self.pointer(*self.at, 0)
