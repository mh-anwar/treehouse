"""The windows on a private screen (lib/sbscreenhost.py): which there are, whose, where, and asking the window manager to
bring one forward or close it. A few requests of the X11 protocol over the screen's own socket, so no extra program is
needed. Also writes the screen's X key. Stdlib only.
"""

import os
import socket
import struct

WILD = 65535        # a key entry for every address and every display number: the server picks its number later
MAX_REPLY = 4 << 20


class XError(Exception):
    pass


def write_key(path):
    """A new random X key, readable by this account only. Without one an X server lets every account on the machine in."""
    key = os.urandom(16)
    name = b"MIT-MAGIC-COOKIE-1"
    entry = struct.pack(">HHHH", WILD, 0, 0, len(name)) + name + struct.pack(">H", len(key)) + key
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(entry)
    return key


def pad(b):
    return b + b"\0" * (-len(b) % 4)


class X11:
    def __init__(self, display, key, timeout=3):
        s = self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(f"/tmp/.X11-unix/X{int(display)}")
            name = b"MIT-MAGIC-COOKIE-1"
            s.sendall(struct.pack("<BxHHHHxx", 0x6c, 11, 0, len(name) if key else 0, len(key))
                      + (pad(name) + pad(key) if key else b""))
            ok, _, _, _, n = struct.unpack("<BBHHH", self._exact(8))
            body = self._exact(n * 4)
            if ok != 1:
                raise XError("the X server refused the key")
        except (OSError, struct.error) as e:
            s.close()
            raise XError(str(e)) from None
        vendor, formats = struct.unpack_from("<H", body, 16)[0], body[21]
        self.root = struct.unpack_from("<I", body, 32 + (vendor + 3) // 4 * 4 + formats * 8)[0]
        self.atoms, self.seq = {}, 0

    def close(self):
        self.s.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def _exact(self, n):
        if n > MAX_REPLY:
            raise XError("too large an answer")
        out = bytearray()
        while len(out) < n:
            d = self.s.recv(n - len(out))
            if not d:
                raise XError("the X server hung up")
            out += d
        return bytes(out)

    def _send(self, op, arg, body=b""):
        self.seq = (self.seq + 1) & 0xffff
        self.s.sendall(struct.pack("<BBH", op, arg, 1 + len(body) // 4) + body)

    def _ask(self, op, arg, body=b""):
        """The reply to a request, or None when the server says no (the window is gone)."""
        try:
            self._send(op, arg, body)
            while True:
                head = self._exact(32)
                if head[0] == 1:
                    return head + self._exact(struct.unpack_from("<I", head, 4)[0] * 4)
                if head[0] == 0 and struct.unpack_from("<H", head, 2)[0] == self.seq:
                    return None     # an error for this request; anything else is an event nobody asked for
        except OSError as e:
            raise XError(str(e)) from None

    def atom(self, name):
        if name not in self.atoms:
            n = name.encode()
            r = self._ask(16, 0, struct.pack("<Hxx", len(n)) + pad(n))
            self.atoms[name] = struct.unpack_from("<I", r, 8)[0] if r else 0
        return self.atoms[name]

    def prop(self, win, name):
        """(bits per item, bytes) of a window's property; (0, b"") without one."""
        r = self._ask(20, 0, struct.pack("<IIIII", win, self.atom(name), 0, 0, 1 << 16))
        if not r or not r[1]:
            return 0, b""
        return r[1], r[32:32 + struct.unpack_from("<I", r, 16)[0] * r[1] // 8]

    def numbers(self, win, name):
        bits, data = self.prop(win, name)
        return list(struct.unpack(f"<{len(data) // 4}I", data)) if bits == 32 else []

    def text(self, win, *names):
        for n in names:
            data = self.prop(win, n)[1]
            if data:
                return data.decode("utf-8" if n.startswith("_NET") else "latin-1", "replace")
        return ""

    def windows(self):
        """What the window manager lists, oldest first: {id, title, app, pid, x, y, w, h, active}. x, y: of the content on
        the screen, without the title bar."""
        active = (self.numbers(self.root, "_NET_ACTIVE_WINDOW") or [0])[0]
        out = []
        for win in self.numbers(self.root, "_NET_CLIENT_LIST")[:200]:
            geo = self._ask(14, 0, struct.pack("<I", win))
            at = self._ask(40, 0, struct.pack("<IIhh", win, self.root, 0, 0))
            attrs = self._ask(3, 0, struct.pack("<I", win))
            if not geo or not at or not attrs or attrs[26] != 2:    # gone, or not on the screen
                continue
            x, y = struct.unpack_from("<hh", at, 12)
            w, h = struct.unpack_from("<HH", geo, 16)
            cls = [c for c in self.text(win, "WM_CLASS").split("\0") if c]
            title = "".join(c if c.isprintable() else " " for c in self.text(win, "_NET_WM_NAME", "WM_NAME"))[:200]
            out.append({"id": f"0x{win:x}", "title": title, "app": cls[-1] if cls else "",
                        "pid": (self.numbers(win, "_NET_WM_PID") or [0])[0], "x": x, "y": y, "w": w, "h": h,
                        "active": win == active})
        return out

    def tell(self, win, name, *data):
        """Ask the window manager for something about a window (EWMH)."""
        data = (list(data) + [0] * 5)[:5]
        event = struct.pack("<BBHII5I", 33, 32, 0, win, self.atom(name), *data)
        self._send(25, 0, struct.pack("<II", self.root, (1 << 19) | (1 << 20)) + event)
        self._ask(43, 0)            # a round trip: the request has arrived

    def focus(self, win):
        self.tell(win, "_NET_ACTIVE_WINDOW", 2, 0)

    def ask_close(self, win):
        self.tell(win, "_NET_CLOSE_WINDOW", 0, 2)

    def fill(self, win):
        self.tell(win, "_NET_WM_STATE", 1, self.atom("_NET_WM_STATE_MAXIMIZED_VERT"),
                  self.atom("_NET_WM_STATE_MAXIMIZED_HORZ"), 2)
