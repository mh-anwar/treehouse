"""Test browsers on another machine (lib/sbbrowser.py): the whole way with stand-ins for ssh, bubblewrap and Chromium,
and the decisions about what may move and where."""
import fcntl
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
import sbbrowser as b  # noqa: E402

SHIM = os.path.join(sbtestenv.ROOT, "bin", "sharedbox-route-shim")
LIB = os.path.join(sbtestenv.ROOT, "lib")


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


# either side of sharedbox-browser, with the test's folder as the account's home
SIDE = '''
import os, pwd, sys
real = pwd.getpwuid
pwd.getpwuid = lambda u: type("P", (), {"pw_dir": %r, "pw_name": "alice"})
sys.path.insert(0, %r)
import sbbrowser as b
b.SILENT_S, b.BEAT_S = 2, 0.3
b.room = lambda: True
b.main_serve() if sys.argv[1] == "serve" else b.main_browser(sys.argv[2:])
'''
SSH = '''
import os, sys
if os.environ.get("FAR") == "down": sys.exit(255)
os.execvp("sh", ["sh", "-c", sys.argv[-1]])
'''
BWRAP = '''
import os, sys
a = sys.argv[1:]
lib = a[a.index("/run/treehouse-lib") - 1]
rest = [x.replace("/run/treehouse-lib", lib) for x in a[a.index("--", a.index("--chdir")) + 1:]]
os.execv(rest[0], rest)
'''
# answers like Chromium would, over its pipes; "here" or "there" tells which side it was started on
CHROME = '''
import json, os, socket, sys
proxy = next((a.split("//")[1] for a in sys.argv if a.startswith("--proxy-server=")), "")
r, w = os.fdopen(3, "rb", 0), os.fdopen(4, "wb", 0)
def get(host, port):
    h, p = proxy.split(":") if proxy else (host, port)
    s = socket.create_connection((h, int(p)))
    if proxy:
        s.sendall(b"\\5\\1\\0"); s.recv(2)
        s.sendall(b"\\5\\1\\0\\3" + bytes([len(host)]) + host.encode() + port.to_bytes(2, "big"))
        if s.recv(10)[1]: return "ERR_SOCKS_CONNECTION_FAILED"
    s.sendall(b"GET / HTTP/1.0\\r\\n\\r\\n")
    n = 0
    while x := s.recv(65536): n += len(x)
    return n
buf = b""
print("DevTools listening", file=sys.stderr, flush=True)
while x := r.read(65536):
    buf += x
    while b"\\0" in buf:
        m, buf = buf.split(b"\\0", 1)
        d = json.loads(m); p = d.get("params") or {}; out = {}
        if d["method"] == "Browser.getVersion": out = {"side": "there" if proxy else "here"}
        elif d["method"] == "get": out = {"got": get(p["h"], p["p"])}
        elif d["method"] == "DOM.setFileInputFiles": out = {"read": [open(f).read() for f in p["files"]]}
        elif d["method"] == "Browser.setDownloadBehavior": folder = p["downloadPath"]
        elif d["method"] == "download":
            open(folder + "/g1", "w").write("a,b")
            w.write(json.dumps({"method": "Browser.downloadProgress", "params": {"guid": "g1", "state": "completed"}}).encode() + b"\\0")
        elif d["method"] == "Browser.close": sys.exit(7)
        w.write(json.dumps({"id": d["id"], "result": out}, separators=(",", ":")).encode() + b"\\0")
'''


class Whole(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="sbbrowser-"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        d, py = self.d, f"#!{sys.executable}\n"
        self.exe = f"{d}/home/.cache/ms-playwright/chrome-1/x/chrome"
        write(self.exe, py + CHROME, 0o755)
        write(os.path.dirname(self.exe) + "/icudtl.dat", "")
        write(f"{d}/side", py + SIDE % (f"{d}/home", LIB), 0o755)
        write(f"{d}/bin/ssh", py + SSH, 0o755)
        write(f"{d}/bin/bwrap", py + BWRAP, 0o755)
        write(f"{d}/bin/systemd-run", '#!/bin/bash\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n', 0o755)
        write(f"{d}/conf", "BROWSER_SLOTS=auto\nBROWSER_SLOTS=2\n")
        for i in range(4):
            write(f"{d}/slots/{i}", "", 0o444)
        write(f"{d}/project/.git/HEAD", "")
        key = b.kit(self.exe, f"{d}/home")["key"]
        write(f"{d}/home/{b.KITS}/{key}/ready", "")
        self.rooms = f"{d}/run/treehouse-route/browser-rooms.json"
        self.kits = {"oakbox": {key: {"ok": True, "at": time.time(), "system": os.path.realpath(b.SYSTEM)}}}
        self.room(6.0)
        self.state = f"{d}/home/.sharedbox/route/browsers.json"
        write(self.state, json.dumps({"kits": self.kits}))

    def room(self, score):
        write(self.rooms, json.dumps({"at": time.time(), "on": True, "rows": [
            {"name": "birchbox", "here": True, "ok": True, "score": 0.0, "dest": "", "ssh": ["ssh"]},
            {"name": "oakbox", "here": False, "ok": True, "score": score, "dest": "oakbox", "ssh": ["ssh"]}]}))

    def start(self, *extra, **env):
        """Starts it the way Playwright does. ask(method, **params) gives the answer."""
        low = [*os.pipe(), *os.pipe()]
        cr, cw, ar, aw = [fcntl.fcntl(x, fcntl.F_DUPFD_CLOEXEC, 50) for x in low]      # not 3 or 4 themselves
        for x in low:
            os.close(x)
        self.p = subprocess.Popen(
            ["bash", "-c", f'exec "$@" 3<&{cr} 4>&{aw} {cr}<&- {aw}>&-', "x", f"{self.d}/side", "start", self.exe, "--headless",
             "--remote-debugging-pipe", *extra], pass_fds=(cr, aw), stderr=subprocess.PIPE, cwd=self.d + "/project",
            env=dict(os.environ, PATH=f"{self.d}/bin:{os.environ['PATH']}", XDG_RUNTIME_DIR=self.d + "/run",
                     TREEHOUSE_BROWSER_SERVE=self.d + "/side", TREEHOUSE_ROUTE="why",
                     TREEHOUSE_BROWSER_SLOTS=self.d + "/slots", TREEHOUSE_CONF=self.d + "/conf", **env))
        os.close(cr)
        os.close(aw)
        p, w, r, self.n, self.events = self.p, os.fdopen(cw, "wb", 0), os.fdopen(ar, "rb"), 0, []

        def done():
            w.close()
            p.kill()
            p.wait()
            p.stderr.close()
            r.close()
        self.addCleanup(done)

        def ask(method, **params):
            self.n += 1
            w.write(json.dumps({"id": self.n, "method": method, "params": params}).encode() + b"\0")
            while True:
                m = b""
                while not m.endswith(b"\0"):
                    x = r.read(1)
                    if not x:
                        raise EOFError
                    m += x
                d = json.loads(m[:-1])
                if d.get("id") == self.n:
                    return d.get("result", d.get("error"))
                self.events.append(d)
        return ask

    def test_the_browser_runs_there_and_reaches_the_app_here(self):
        size = 5 << 20      # several times what may be on its way unread

        class App(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * size)

            def log_message(self, *a):
                pass
        app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        ask = self.start()
        self.assertEqual(ask("Browser.getVersion"), {"side": "there"})
        self.assertGreater(ask("get", h="localhost", p=app.server_port)["got"], size)
        self.assertEqual(ask("get", h="localhost", p=1), {"got": "ERR_CONNECTION_REFUSED"})
        up = self.d + "/up.txt"
        write(up, "hello")
        self.assertEqual(ask("DOM.setFileInputFiles", files=[up]), {"read": ["hello"]})
        self.assertIn("couldn't be copied", ask("DOM.setFileInputFiles", files=[up + ".gone"])["message"])
        os.mkdir(self.d + "/dl")
        ask("Browser.setDownloadBehavior", downloadPath=self.d + "/dl")
        ask("download")
        with open(self.d + "/dl/g1") as f:
            self.assertEqual(f.read(), "a,b")
        self.assertEqual(self.events[-1]["method"], "Browser.downloadProgress")
        with self.assertRaises(EOFError):
            ask("Browser.close")
        self.assertEqual(self.p.wait(5), 7)
        with open(self.state) as f:
            self.assertEqual(json.load(f)["ran"]["oakbox"]["n"], 1)

    def test_a_machine_that_does_not_answer_costs_nothing_but_time(self):
        ask = self.start(FAR="down")
        self.assertEqual(ask("Browser.getVersion"), {"side": "here"})
        with open(self.state) as f:
            self.assertIn("oakbox", json.load(f)["away"])
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "here"})      # it isn't asked again for a while

    def test_a_connection_that_breaks_says_so_and_the_next_browser_starts_here(self):
        ask = self.start()
        ask("Browser.getVersion")
        kids = subprocess.run(["pgrep", "-P", str(self.p.pid)], capture_output=True, text=True).stdout.split()
        subprocess.run(["kill", "-9", *kids], check=True)
        with self.assertRaises(EOFError):
            ask("Browser.getVersion")
        self.assertEqual(self.p.wait(5), 1)
        self.assertIn("run it again", self.p.stderr.read().decode())
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "here"})

    def test_pages_from_this_machines_disk_are_refused_and_the_project_stays(self):
        ask = self.start()
        self.assertIn("can't open files of this machine", ask("Page.navigate", url="file:///x.html")["message"])
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "here"})

    def test_a_machine_takes_only_so_many(self):
        """The limit is the machine's own: what the asking side knew a moment ago doesn't count."""
        first = [self.start() for _ in range(2)]
        self.assertEqual([a("Browser.getVersion") for a in first], [{"side": "there"}] * 2)
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "here"})
        with self.assertRaises(EOFError):
            first[0]("Browser.close")
        time.sleep(0.5)
        with open(self.state) as f:
            d = json.load(f)
        self.assertLess(d["away"]["oakbox"]["until"], time.time() + b.FULL_S + 1)
        write(self.state, json.dumps(dict(d, away={})))
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "there"})

    def test_a_full_machine_is_left_alone(self):
        self.room(1.0)
        self.assertEqual(self.start()("Browser.getVersion"), {"side": "here"})


class Decide(unittest.TestCase):
    def why(self, *args):
        try:
            b.looked_at(["/x/chrome", "--headless", "--remote-debugging-pipe", *args])
        except b.No as e:
            return str(e)
        return ""

    def test_what_stays(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.why("--user-data-dir=/tmp/playwright_chromiumdev_profile-x", "--no-startup-window", "about:blank"), "")
            self.assertIn("proxy", self.why("--proxy-server=http://localhost:1"))
            self.assertIn("folder", self.why(f"--load-extension={d}"))
            self.assertIn("kept", self.why("--user-data-dir=/home/alice/profile"))
            self.assertIn("page", self.why("https://example.net"))
            write(d + "/playwright-x/Default", "")
            self.assertIn("saved", self.why(f"--user-data-dir={d}/playwright-x"))
            write(d + "/cam.y4m", "x")
            self.assertEqual(b.looked_at(["c", "--headless", "--remote-debugging-pipe", f"--use-file={d}/cam.y4m"])[1], [d + "/cam.y4m"])

    def test_which_machine(self):
        def row(n, score, here=False):
            return {"name": n, "here": here, "ok": True, "score": score}
        rows, ok = [row("a", 1, True), row("b", 9), row("c", 5)], {"ok": True, "at": 1e6, "system": "s"}
        self.assertEqual(b.choose(rows, {"b": {"k": ok}, "c": {"k": ok}}, {}, "k", 1e6 + 1, "s")[0]["name"], "b")
        best, get = b.choose(rows, {"b": {"k": dict(ok, ok=False)}}, {}, "k", 1e6 + 1, "s")
        self.assertEqual((best, [r["name"] for r in get]), (None, ["c"]))
        self.assertEqual(b.choose(rows, {"b": {"k": ok}, "c": {"k": ok}}, {"b": {"until": 1e6 + 9}}, "k", 1e6 + 1, "s")[0]["name"], "c")
        self.assertIsNone(b.choose(rows, {"b": {"k": ok}}, {}, "k", 1e6 + 1, "after an update")[0])
        self.assertIsNone(b.choose([row("a", 9.5, True), row("b", 9)], {"b": {"k": ok}}, {}, "k", 1e6 + 1, "s")[0])

    def test_room_is_left_for_the_machines_own_work(self):
        with tempfile.TemporaryDirectory() as d:
            for free, load, cores, want in ((9, 1.0, 8, True), (9, 5.5, 8, False), (3.5, 0, 8, False), (9, 0, 2, True), (9, 0.5, 2, False)):
                write(d + "/m", f"MemTotal: {16 << 20} kB\nMemAvailable: {int(free * (1 << 20))} kB\n")
                self.assertEqual(b.room(load, cores, d + "/m"), want, (free, load, cores))
        self.assertEqual((b.limit(12), b.limit(1)), (6, 1))

    def test_browsers_started_together_spread_out(self):
        with tempfile.TemporaryDirectory() as d:
            write(d + "/c", json.dumps({"rows": [{"name": "b", "score": 5}, {"name": "c", "score": 4.5}]}))
            for _ in range(2):
                b.taken(d + "/c", "b")
            with open(d + "/c") as f:
                self.assertEqual([r["score"] for r in json.load(f)["rows"]], [3.6, 4.5])

    def test_a_request_cannot_mount_over_the_system(self):
        h = {"v": b.PROTO, "key": "0" * 16, "exe": "/home/alice/.cache/x/chrome", "dir": "/home/alice/.cache/x", "home": "/home/alice",
             "fonts": [".fonts"], "user": "alice", "host": "birchbox", "args": ["--headless"]}
        self.assertTrue(b.fine(h))
        for k, v in (("dir", "/etc/x"), ("dir", "/home/alice/../../etc"), ("key", "../x"), ("fonts", ["/etc"]), ("v", 9), ("exe", "/bin/sh")):
            self.assertFalse(b.fine(dict(h, **{k: v})), (k, v))

    def test_messages_cut_anywhere(self):
        whole = [b'{"id":1}', b'{"id":2,"x":"' + b"y" * 99 + b'"}', b"{}"]
        stream = b"\0".join(whole) + b"\0"
        for n in (1, 7, 50, 1000):
            m, got = b.Messages(), []
            for i in range(0, len(stream), n):
                got += m.add(stream[i:i + n])
            self.assertEqual(got, whole, n)


class Shim(unittest.TestCase):
    def test_the_hook_is_loaded_only_for_browser_tests_where_it_is_turned_on(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(d + "/route-bin")
            os.symlink(SHIM, d + "/route-bin/pnpm")
            write(d + "/real/pnpm", '#!/bin/sh\necho "$NODE_OPTIONS"\n', 0o755)
            write(d + "/lib/browser-hook.cjs", "")

            def run(conf, *argv, **env):
                write(d + "/conf", conf)
                return subprocess.run([d + "/route-bin/pnpm", *argv], capture_output=True, text=True, env={
                    "PATH": f"{d}/route-bin:{d}/real:{os.environ['PATH']}", "SHAREDBOX_LIB": d + "/lib",
                    "TREEHOUSE_CONF": d + "/conf", **env}).stdout.strip()
            on, hook = 'ROUTE_CHECKS="pure test browser"\n', f"--require={d}/lib/browser-hook.cjs"
            self.assertEqual(run(on, "exec", "playwright", "test"), hook)
            self.assertEqual(run(on, "test:e2e", NODE_OPTIONS="--inspect"), hook + " --inspect")
            self.assertEqual(run('ROUTE_CHECKS="pure test"\n', "test:e2e"), "")
            self.assertEqual(run(on, "install"), "")
            self.assertEqual(run(on, "test:e2e", TREEHOUSE_ROUTE="local"), "")


if __name__ == "__main__":
    unittest.main()
