"""Watching a private screen (lib/sbscreenhost.py) and taking it over, in a web page: lib/sbscreenpage.py is the page, this
serves it and carries the picture and the input.

Who gets in: every account on the machine can reach a port on 127.0.0.1, so the page alone shows nothing. A link carries a
key that works once and for KEY_FOR seconds, behind the # (browsers don't send that part anywhere). The page swaps it for a
token it keeps to itself; not a cookie, because those go to every port of an address, so also to another account's server.

A page starts by watching: what it sends is only passed on while it has the screen (Host.person). It asks for each picture
when it has drawn the last one, so nothing is made for a page that is hidden, slow or gone.
Stdlib only.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import urllib.parse
import zlib

import sbscreenpage
import sbscreenrfb as rfb

KEY_FOR = 900
MAX_WAITING = 32            # connections that haven't shown a token yet
MAX_IN = 64 << 10           # one message from the page (a pasted text)
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KINDS = {rfb.RAW: 0, rfb.COPY: 1, rfb.RESIZED: 2}


class View:
    def __init__(self, host):
        self.host = host
        self.keys = {}              # sha256 of a link's key -> when it stops working
        self.tokens = set()         # sha256 of what pages got for one
        self.pages = set()          # open connections
        self.servers = {}           # address -> server
        self.port = None
        self.waiting = {}           # connections without a token so far, oldest first

    async def link(self, address=None, ports=None):
        """A new one-time link's parts. address: also listen there (Tailscale's), for a person's own browser."""
        for a in ["127.0.0.1"] + ([address] if address else []):
            if a in self.servers:
                continue
            for port in [self.port] if self.port else [*(ports or []), 0]:
                try:
                    srv = await asyncio.start_server(self.client, a, port, limit=MAX_IN)
                    break
                except OSError as e:
                    err = e
            else:
                raise rfb.ScreenError(f"can't open the viewer on {a}: {err.strerror}")
            self.servers[a] = srv
            self.port = srv.sockets[0].getsockname()[1]
        now = time.monotonic()
        self.keys = {k: t for k, t in self.keys.items() if t > now}
        key = secrets.token_urlsafe(24)
        self.keys[self.hash(key)] = now + KEY_FOR
        return {"port": self.port, "key": key, "expires_in": KEY_FOR}

    @staticmethod
    def hash(s):
        return hashlib.sha256(s.encode()).hexdigest()

    def close(self):
        for s in self.servers.values():
            s.close()
        for p in list(self.pages):
            p.stop()

    def connected(self, who):
        return any(p.token == who for p in self.pages)

    def watching(self):
        return len(self.pages)

    def tell_all(self):
        for p in self.pages:
            p.state()

    # ---------- the few requests a page makes ----------

    async def client(self, r, w):
        self.waiting[w] = True
        if len(self.waiting) > MAX_WAITING:     # any account can open them: the oldest goes, never the person who comes now
            next(iter(self.waiting)).close()
            self.waiting.pop(next(iter(self.waiting)))
        try:
            head = (await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)).decode("latin-1").split("\r\n")
            method, target, _ = head[0].split(" ", 2)
            h = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in head[1:] if ln)}
            path = target.split("?", 1)[0]
            if method == "GET" and path == "/":
                await self.answer(w, 200, sbscreenpage.PAGE.encode(), "text/html; charset=utf-8")
            elif method == "POST" and path == "/key":
                n = int(h.get("content-length", "0"))
                body = await asyncio.wait_for(r.readexactly(n), 10) if 0 < n <= 200 else b""
                token = self.swap(body.decode("ascii", "replace"))
                await self.answer(w, 200 if token else 403, token.encode(), "text/plain")
            elif method == "GET" and path == "/live" and h.get("upgrade", "").lower() == "websocket" and self.same_site(h):
                await self.live(r, w, h)
            else:
                await self.answer(w, 404, b"Not here", "text/plain")
        except (ValueError, KeyError, TypeError, ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            pass
        finally:
            self.waiting.pop(w, None)
            w.close()

    @staticmethod
    def same_site(h):
        """Not another web page's script. Through the public link the outer name is in X-Forwarded-Host."""
        origin = urllib.parse.urlsplit(h.get("origin", "")).netloc.lower()
        return origin in (h.get("host", "").lower(), h.get("x-forwarded-host", "").lower()) and bool(origin)

    def swap(self, key):
        """A token for a link's key, which is used up; "" when it isn't one, or was used, or is too old."""
        if self.keys.pop(self.hash(key), 0) < time.monotonic():
            return ""
        token = secrets.token_urlsafe(32)
        self.tokens.add(self.hash(token))
        return token

    @staticmethod
    async def answer(w, code, body, kind):
        w.write((f"HTTP/1.1 {code} {'OK' if code == 200 else 'No'}\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n"
                 "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nX-Content-Type-Options: nosniff\r\n"
                 f"Content-Security-Policy: {sbscreenpage.POLICY}\r\nConnection: close\r\n\r\n").encode() + body)
        await w.drain()

    async def live(self, r, w, h):
        accept = base64.b64encode(hashlib.sha1(h["sec-websocket-key"].encode() + GUID).digest()).decode()
        zipped = "permessage-deflate" in h.get("sec-websocket-extensions", "")
        w.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 f"Sec-WebSocket-Accept: {accept}\r\n" + ("Sec-WebSocket-Extensions: permessage-deflate; "
                 "server_no_context_takeover; client_no_context_takeover\r\n" if zipped else "") + "\r\n").encode())
        page = Page(self, r, w, zipped)
        first = await asyncio.wait_for(page.receive(), 10)
        token = self.hash(str((first or {}).get("token")))
        if not any(hmac.compare_digest(token, t) for t in self.tokens):
            await page.send({"t": "denied"})
            return
        page.token = token
        self.waiting.pop(w, None)
        await page.run()


class Page:
    """One open page: its own connection to the picture, its input."""

    def __init__(self, view, r, w, zipped):
        self.view, self.host, self.r, self.w, self.zipped = view, view.host, r, w, zipped
        self.token = None
        self.rfb = None
        self.sending = asyncio.Lock()
        self.fresh = True

    def stop(self):
        self.w.close()

    @property
    def has_it(self):
        return self.host.person is not None and self.host.person == self.token

    def state(self):
        who = "you" if self.has_it else "someone" if self.host.person else "agent"
        asyncio.ensure_future(self.send({"t": "state", "control": who}))

    async def run(self):
        self.view.pages.add(self)
        try:
            self.rfb = await rfb.Rfb(self.picture).open(self.host.path("view.sock"))
            await self.send({"t": "hello", "w": self.rfb.w, "h": self.rfb.h, "name": self.host.s["name"]})
            self.state()
            while (m := await self.receive()) is not None:
                await self.message(m)
        finally:
            self.view.pages.discard(self)
            if self.rfb:
                self.rfb.close()
            if self.has_it:
                self.host.person_seen = time.monotonic()
                self.host.rfb.let_go()

    async def message(self, m):
        t, host = m.get("t"), self.host
        if t == "next":                 # it has drawn the last picture and can be seen
            self.rfb.ask(fresh=self.fresh or bool(m.get("all")))
            self.fresh = False
            return
        if t == "take":
            host.take_over(self.token)
        elif not self.has_it:
            return                      # watching only, whatever the page sends
        elif t == "give":
            host.rfb.let_go()
            host.give_back()
        elif t == "mouse":
            host.rfb.pointer(int(m["x"]), int(m["y"]), int(m["b"]) & 0x7f)
        elif t == "key":
            sym = int(m["s"])
            if 0x20 <= sym <= 0x0110ffff:
                host.rfb.key(sym, bool(m["d"]))
        elif t == "text":
            for c in str(m["s"]).replace("\r\n", "\n"):
                try:
                    sym = rfb.keysym(c)
                except rfb.ScreenError:
                    continue
                host.rfb.key(sym, True)
                host.rfb.key(sym, False)
                await asyncio.sleep(0.004)
        await host.flush()

    async def picture(self, pieces):
        """One change of the screen as one message: [kind, x, y, w, h, pixels or where it was copied from]..."""
        out = bytearray()
        for x, y, w, h, enc, data in pieces:
            out += struct.pack(">BHHHH", KINDS[enc], x, y, w, h) + data
        await self.send(bytes(out))

    # ---------- WebSocket (RFC 6455, 7692) ----------

    async def send(self, m):
        op, data = (1, json.dumps(m).encode()) if isinstance(m, dict) else (2, m)
        first = 0x80 | op
        if self.zipped and len(data) > 512:
            def pack():
                z = zlib.compressobj(1, zlib.DEFLATED, -15)
                return (z.compress(data) + z.flush(zlib.Z_SYNC_FLUSH))[:-4]
            data = await asyncio.to_thread(pack) if len(data) > 1 << 17 else pack()
            first |= 0x40
        n = len(data)
        size = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 1 << 16 else b"\x7f" + struct.pack(">Q", n)
        try:
            async with self.sending:
                self.w.write(bytes([first]) + size + data)
                await self.w.drain()
        except (ConnectionError, RuntimeError):
            pass

    async def receive(self):
        """The next message as a dict, or None when the page is gone."""
        try:
            while True:
                a, b = await self.r.readexactly(2)
                n = b & 0x7f
                if n == 126:
                    n = struct.unpack(">H", await self.r.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", await self.r.readexactly(8))[0]
                if not b & 0x80 or n > MAX_IN or not a & 0x80:
                    return None         # unmasked, huge or in parts: not our page
                mask = await self.r.readexactly(4)
                data = await self.r.readexactly(n)
                data = (int.from_bytes(data, "little") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "little")).to_bytes(n, "little")
                op = a & 0xf
                if op == 8:
                    return None
                if op == 9:
                    async with self.sending:
                        self.w.write(bytes([0x8a, len(data)]) + data)
                if op != 1:
                    continue
                if a & 0x40:
                    z = zlib.decompressobj(-15)
                    data = z.decompress(data + b"\0\0\xff\xff", MAX_IN)
                m = json.loads(data)
                return m if isinstance(m, dict) else None
        except (asyncio.IncompleteReadError, ConnectionError, ValueError, zlib.error):
            return None
