"""The private screen (`box screen`) without an X server: keys by name, pictures, whose screen it is, and the viewer page's
door: one-time links, watching only, taking over and giving back. nix/tests/screen.nix has the real thing."""
import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import time
import types
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbscreen  # noqa: E402
import sbscreenhost  # noqa: E402
import sbscreenrfb as rfb  # noqa: E402
import sbscreenview  # noqa: E402
import sbscreenx  # noqa: E402


class Keys(unittest.TestCase):
    def test_text_becomes_what_a_keyboard_sends(self):
        self.assertEqual([rfb.keysym(c) for c in "aé\n\t€漢"], [0x61, 0xe9, 0xff0d, 0xff09, 0x010020ac, 0x01006f22])
        with self.assertRaises(rfb.ScreenError):
            rfb.keysym("\x1b")

    def test_combinations(self):
        ctrl, shift, alt = 0xffe3, 0xffe1, 0xffe9
        for text, want in {"F5": ([], 0xffc2), "ctrl+S": ([ctrl], ord("s")), "ctrl+shift+t": ([ctrl, shift], ord("T")),
                           "shift+1": ([shift], ord("!")), "ctrl++": ([ctrl], ord("+")), "+": ([], ord("+")),
                           "A": ([], ord("A")), "alt+F4": ([alt], 0xffc1), "shift": ([], shift)}.items():
            self.assertEqual(rfb.combo(text), want, text)
        for bad in ("ctrl+nope", "hyper+a", "ctrl+"):
            with self.assertRaises(rfb.ScreenError):
                rfb.combo(bad)


class Pictures(unittest.TestCase):
    def test_png_and_cut_out(self):
        px = bytes(range(4 * 4 * 3 * 1)) * 2                 # 6 wide, 4 high
        data = rfb.png(6, 4, px)
        self.assertEqual(struct.unpack(">II", data[16:24]), (6, 4))
        n = struct.unpack(">I", data[33:37])[0]
        rows = zlib.decompress(data[41:41 + n])
        self.assertEqual(rows[:7], b"\0" + px[0:3] + px[4:7])
        self.assertEqual(rfb.crop(6, px, (1, 2, 2, 1)), px[(2 * 6 + 1) * 4:(2 * 6 + 3) * 4])

    def host(self, at=(0, 0)):
        h = sbscreenhost.Host({"dir": "/nowhere", "files": "/nowhere", "size": [100, 100]})
        h.rfb = rfb.Rfb()
        h.rfb.at = h.rfb.was = at
        return h

    def test_an_old_picture_is_never_called_new(self):
        h, a = self.host(at=(0, 0)), bytes(100 * 100 * 4)
        self.assertIsNone(h.compare(100, a))
        self.assertIs(h.compare(100, a), False)
        near, far = bytearray(a), bytearray(a)
        near[(5 * 100 + 5) * 4] = 9
        far[(90 * 100 + 90) * 4] = 9
        self.assertEqual(h.compare(100, bytes(near)), "pointer")
        self.assertIs(h.compare(100, bytes(far)), True)

    def test_an_undrawn_window_has_one_colour(self):
        h, win = self.host(at=(20, 20)), {"x": 0, "y": 0, "w": 100, "h": 100}
        px = bytearray(b"\x10\x20\x30\0" * 10000)
        px[(20 * 100 + 20) * 4] = 0xff                       # the pointer's own picture doesn't count
        self.assertEqual(h.colours(100, bytes(px), win), 1)
        px[(80 * 100 + 80) * 4] = 0xff
        self.assertEqual(h.colours(100, bytes(px), win), 2)

    def test_the_answer_says_so(self):
        r = {"path": "/x.png", "size": [1, 1], "at": [0, 0], "taken": "now", "settled": True, "changed": False}
        self.assertIn("Nothing on the screen has changed", sbscreen.shot_text(r))
        self.assertIn("still moving", sbscreen.shot_text(dict(r, changed=True, settled=False)))
        r = {"started": False, "exited": None, "windows": [], "log": "/l", "output": ""}
        self.assertIn("hasn't shown a window yet", sbscreen.run_text(r, "app"))
        self.assertNotIn("is open", sbscreen.run_text(dict(r, exited=0), "app"))


class Whose(unittest.TestCase):
    def owner(self, procs, pid=10):
        """procs: {pid: (parent, comm, control group)}"""
        return sbscreen.owner(pid, read=lambda p: (procs[p][1], [procs[p][1]]) if p in procs else None,
                              stat=lambda p: (procs[p][0], p * 100) if p in procs else None,
                              group=lambda p: procs[p][2] if p in procs else None)

    def test_the_nearest_agent(self):
        self.assertEqual(self.owner({10: (9, "box", "a"), 9: (8, "bash", "a"), 8: (7, "claude", "a"), 7: (2, "claude", "a"),
                                     2: (1, "systemd", "b")}), [8, 800])

    def test_a_terminal_without_an_agent(self):
        self.assertEqual(self.owner({10: (9, "box", "a"), 9: (8, "bash", "a"), 8: (2, "bash", "a"), 2: (1, "t3", "b")}), [8, 800])

    def test_never_something_outside_its_control_group(self):
        self.assertIsNone(self.owner({10: (9, "box", "a"), 9: (1, "claude", "b")}))

    def test_the_key_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "xauth")
            os.umask(os.umask(0))
            key = sbscreenx.write_key(p)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            with open(p, "rb") as f:
                self.assertTrue(f.read().endswith(key))
            self.assertNotEqual(key, bytes(16))


async def x_server(path, got):
    """The X server's viewer side: a red 8x4 screen; what is pressed lands in `got`."""
    async def serve(r, w):
        w.write(b"RFB 003.008\n")
        await r.readexactly(12)
        w.write(b"\x01\x01")
        await r.readexactly(1)
        w.write(bytes(4))
        await r.readexactly(1)
        w.write(struct.pack(">HH", 8, 4) + bytes(16) + struct.pack(">I", 1) + b"s")
        try:
            while True:
                k = (await r.readexactly(1))[0]
                if k == 0:
                    await r.readexactly(19)
                elif k == 2:
                    await r.readexactly(4 * struct.unpack(">xH", await r.readexactly(3))[0])
                elif k == 3:
                    if not (await r.readexactly(9))[0]:
                        w.write(struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, 8, 4, 0) + b"\xff\0\0\0" * 32)
                else:
                    got.append((k, *struct.unpack(*((">BxxI", await r.readexactly(7)) if k == 4 else (">BHH", await r.readexactly(5))))))
        except asyncio.IncompleteReadError:
            w.close()
    return await asyncio.start_unix_server(serve, path)


async def http(port, method, path, body="", headers=""):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: {len(body)}\r\n{headers}\r\n{body}".encode())
    out = await r.read()
    w.close()
    head, _, rest = out.partition(b"\r\n\r\n")
    return int(head.split()[1]), head.decode(), rest.decode()


class Page:
    async def open(self, port, token, origin=None):
        self.r, self.w = await asyncio.open_connection("127.0.0.1", port)
        self.w.write((f"GET /live HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {origin or f'http://127.0.0.1:{port}'}\r\n"
                      f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {base64.b64encode(bytes(16)).decode()}\r\n\r\n").encode())
        self.head = (await self.r.readuntil(b"\r\n\r\n")).decode()
        if " 101 " in self.head:
            self.send(token=token)
        return self

    def send(self, **m):
        d = json.dumps(m).encode()
        self.w.write(bytes([0x81, 0x80 | len(d)]) + b"\1\2\3\4" + bytes(c ^ b"\1\2\3\4"[i % 4] for i, c in enumerate(d)))

    async def next(self, t=None):
        """The next message (of kind t): a dict, or the bytes of a picture."""
        while True:
            a, n = await asyncio.wait_for(self.r.readexactly(2), 5)
            if n == 126:
                n = struct.unpack(">H", await self.r.readexactly(2))[0]
            d = await self.r.readexactly(n)
            m = json.loads(d) if a & 0xf == 1 else d
            if t is None or isinstance(m, dict) and m.get("t") == t:
                return m


class Viewer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.got, self.open = [], []
        self.x = await x_server(os.path.join(self.d.name, "view.sock"), self.got)
        self.h = sbscreenhost.Host({"dir": self.d.name, "files": self.d.name, "size": [8, 4], "name": "main", "id": "x"})
        self.h.rfb = await rfb.Rfb().open(os.path.join(self.d.name, "view.sock"))
        self.h.view = self.v = sbscreenview.View(self.h)

    async def asyncTearDown(self):
        for p in self.open:
            p.w.close()
        self.v.close()
        self.h.rfb.close()
        self.x.close()
        await asyncio.sleep(0.05)
        self.d.cleanup()

    async def page(self, port, token, **kw):
        self.open.append(p := await Page().open(port, token, **kw))
        return p

    async def token(self):
        a = await self.v.link()
        return a["port"], (await http(a["port"], "POST", "/key", a["key"]))[2]

    async def test_a_link_works_once_and_not_for_ever(self):
        a = await self.v.link()
        self.assertEqual([s.sockets[0].getsockname()[0] for s in self.v.servers.values()], ["127.0.0.1"])
        code, head, page = await http(a["port"], "GET", "/")
        self.assertEqual(code, 200)
        self.assertNotIn(a["key"], page)
        self.assertNotIn("Set-Cookie", head)                # cookies go to every port, so to other accounts' servers too
        self.assertEqual((await http(a["port"], "POST", "/key", "x" * 32))[0], 403)
        self.assertEqual((await http(a["port"], "POST", "/key", a["key"]))[0], 200)
        self.assertEqual((await http(a["port"], "POST", "/key", a["key"]))[0], 403)
        late = await self.v.link()
        self.v.keys = {k: time.monotonic() - 1 for k in self.v.keys}
        self.assertEqual((await http(late["port"], "POST", "/key", late["key"]))[0], 403)

    async def test_connections_that_say_nothing_keep_nobody_out(self):
        port, token = await self.token()
        first = await self.page(port, token)
        await first.next()
        idle = [await asyncio.open_connection("127.0.0.1", port) for _ in range(sbscreenview.MAX_WAITING + 8)]
        try:
            await asyncio.sleep(0.1)
            self.assertLessEqual(len(self.v.waiting), sbscreenview.MAX_WAITING)
            self.assertEqual((await http(port, "GET", "/"))[0], 200)
            p = await self.page(port, token)
            self.assertEqual((await p.next())["w"], 8)
            self.assertEqual(self.v.watching(), 2)            # the one from before is still there
        finally:
            for _, w in idle:
                w.close()

    async def test_no_way_in_without_a_token_or_from_another_site(self):
        port, token = await self.token()
        p = await self.page(port, "guess")
        self.assertEqual(await p.next(), {"t": "denied"})
        self.assertIn(" 404 ", (await self.page(port, token, origin="https://evil.example")).head)
        self.assertEqual(self.v.watching(), 0)

    async def test_watching_taking_over_and_giving_back(self):
        port, token = await self.token()
        p = await self.page(port, token)
        self.assertEqual((await p.next())["w"], 8)
        self.assertEqual((await p.next("state"))["control"], "agent")
        p.send(t="next")
        self.assertEqual((await p.next())[:13], struct.pack(">BHHHH", 0, 0, 0, 8, 4) + b"\xff\0\0\0")
        p.send(t="mouse", x=3, y=2, b=1)                     # watching only: nothing of this arrives
        p.send(t="key", s=97, d=1)
        p.send(t="text", s="hi")
        await asyncio.sleep(0.1)
        self.assertEqual(self.got, [])
        self.assertEqual(await self.h.do_type({"text": "a"}), {"typed": 1})
        self.got.clear()

        p.send(t="take")
        self.assertEqual((await p.next("state"))["control"], "you")
        for what in (self.h.do_type({"text": "a"}), self.h.do_click({"x": 1, "y": 1}), self.h.do_key({"keys": ["F5"]}),
                     self.h.do_drag({"from": [0, 0], "to": [5, 3]}), self.h.do_scroll({"x": 1, "y": 1, "steps": 1}),
                     self.h.do_run({}), self.h.do_stop({})):
            with self.assertRaisesRegex(rfb.ScreenError, "a person has taken over"):
                await what
        self.assertEqual((await self.h.do_wait({"seconds": 0.05}))["control"], "person")
        p.send(t="key", s=0xffe3, d=1)
        p.send(t="mouse", x=3, y=2, b=1)
        await asyncio.sleep(0.1)
        self.assertEqual(self.got, [(4, 1, 0xffe3), (5, 1, 3, 2)])
        self.got.clear()

        waiting = asyncio.ensure_future(self.h.do_wait({"seconds": 5}))
        await asyncio.sleep(0)
        p.send(t="give")
        self.assertEqual(await waiting, {"control": "agent", "waited": True})
        await asyncio.sleep(0.05)
        self.assertEqual(self.got, [(4, 0, 0xffe3), (5, 0, 3, 2)])      # nothing stays pressed
        await self.h.do_click({"x": 1, "y": 1})

    async def test_a_page_that_goes_away_keeps_the_screen_for_a_while(self):
        port, token = await self.token()
        p = await self.page(port, token)
        p.send(t="take")
        while (await p.next("state"))["control"] != "you":
            pass
        p.w.close()
        await asyncio.sleep(0.1)
        with self.assertRaisesRegex(rfb.ScreenError, "page is closed right now"):
            self.h.mine()
        again = await self.page(port, token)              # the same page, back after a locked phone
        self.assertEqual((await again.next("state"))["control"], "you")

    async def test_a_command_the_person_interrupts_says_how_far_it_came(self):
        async def take():
            await asyncio.sleep(0.03)
            self.h.take_over("somebody")
        t = asyncio.ensure_future(take())
        with self.assertRaisesRegex(rfb.ScreenError, r"\d+ of 500 characters were typed"):
            await self.h.do_type({"text": "a" * 500})
        await t

    async def test_a_picture_waits_for_the_reaction(self):
        """Taken right after a key it would show the screen from before."""
        self.h.rfb.key(97, True)
        t = time.monotonic()
        await self.h.rfb.picture(longest=2.5)
        self.assertGreater(time.monotonic() - t, rfb.QUIET)


class Links(unittest.TestCase):
    """`box screen view`: T3's browser in a T3 thread, else the account's own link; no Tailscale is never an error."""

    def view(self, env, device=False, friend=True, public="https://trees.example.net", ip="100.64.0.7", port=31005):
        sb = types.SimpleNamespace(cfg_int=lambda c, k: {"FRIEND_UID_MIN": 0 if friend else 1 << 30, "FRIEND_UID_MAX": 1 << 31}[k],
                                   port_range=lambda c, u: (31000, 31009), public_url=lambda c: public, tailscale_ip4=lambda: ip)
        got, asked = {}, {}
        a = types.SimpleNamespace(device=device, json=True)

        def ask(s, op, **q):
            asked.update(q)
            return {"port": port, "key": "K", "expires_in": 900}
        old = sbscreen.ask, dict(os.environ)
        sbscreen.ask = ask
        os.environ.pop("T3CODE_THREAD_ID", None)
        os.environ.update(env)
        try:
            sbscreen.view(a, {}, sb, {}, lambda r, text: got.update(r))
        finally:
            sbscreen.ask = old[0]
            os.environ.clear()
            os.environ.update(old[1])
        return got["url"], asked

    def test_links(self):
        t3 = {"T3CODE_THREAD_ID": "x"}
        url, asked = self.view(t3)
        self.assertEqual((url, asked["address"]), ("http://127.0.0.1:31005/#k=K", None))
        self.assertEqual(self.view(t3, device=True)[0], "https://trees.example.net/p/31005/#k=K")
        self.assertEqual(self.view({})[0], "https://trees.example.net/p/31005/#k=K")
        self.assertEqual(self.view({}, friend=False)[0], "http://100.64.0.7:31005/#k=K")
        self.assertEqual(self.view({}, friend=False, ip=None)[0], "http://127.0.0.1:31005/#k=K")
        self.assertNotIn(31000, asked["ports"])             # T3's own two ports
        self.assertNotIn(31009, asked["ports"])


if __name__ == "__main__":
    unittest.main()
