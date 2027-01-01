"""Test browsers on another machine (lib/sbbrowser.py): the whole way with stand-ins for ssh, bubblewrap and Chromium,
and the decisions about what may move and where."""
import contextlib
import fcntl
import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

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


# either side of sharedbox-browser, with the test's folder as the account's home. Both sides are this machine and there is no
# network namespace, so the browser's localhost is 127.7.7.7 here. nix/tests/browsers.nix has the real ones.
PATCH = '''
b.BOX, b.SILENT, b.BEAT_S = %r, 5, 0.2
mirror, reach = b.Far.mirror, b.Near.open
b.Far.mirror = lambda self, ports: mirror(self, [(4, "127.7.7.7", p) for _, _, p in ports])
b.Near.open = lambda self, c, to: reach(self, c, dict(to, h="127.0.0.1"))
b.listening = lambda: [[4, "127.0.0.1", int(p)] for p in open(%r).read().split()]
'''
SIDE = '''
import os, pwd, socket, sys
real = pwd.getpwuid
pwd.getpwuid = lambda u: type("P", (), {"pw_dir": %r, "pw_name": "alice"})
sys.path.insert(0, %r)
import sbbrowser as b
exec(open(%r).read())
ends = socket.socketpair()
os.set_inheritable(ends[1].fileno(), True)
b.wire = lambda ipv6: ends[0].fileno()
b.ask_place = lambda: b.FULL if os.environ.get("FAR") == "full" else ""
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
rest = [x.replace("/run/treehouse-lib", lib).replace("sbbrowser.run_there", "b = sbbrowser; exec(open('%s').read()); b.run_there") for x in a[a.index("--", a.index("--chdir")) + 1:]]
os.execv(rest[0], rest)
'''
# answers like Chromium would, over its pipes; "here" or "there" tells which side it was started on
CHROME = '''
import json, os, socket, sys
there = any("--user-data-dir=" in a and "/box/" in a for a in sys.argv)
r, w = os.fdopen(3, "rb", 0), os.fdopen(4, "wb", 0)
def get(host, port):
    try: s = socket.create_connection(("127.7.7.7" if there else host, port))
    except OSError as e: return type(e).__name__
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
        if d["method"] == "Browser.getVersion": out = {"side": "there" if there else "here", "tz": os.environ.get("TZ"), "proxy": os.environ.get("http_proxy")}
        elif d["method"] == "get": out = {"got": get(p["h"], p["p"])}
        elif d["method"] == "DOM.setFileInputFiles": out = {"read": [open(f).read() for f in p["files"]], "names": [f.split("/")[-1] for f in p["files"]]}
        elif d["method"] == "Browser.setDownloadBehavior": folder = p["downloadPath"]
        elif d["method"] == "download":
            open(folder + "/g1", "w").write("a,b")
            w.write(json.dumps({"method": "Browser.downloadProgress", "params": {"guid": "g1", "state": "completed", "filePath": folder + "/g1"}}).encode() + b"\\0")
        elif d["method"] == "flood":
            for i in range(200): w.write(json.dumps({"method": "log", "params": {"text": "x" * 50000}}).encode() + b"\\0")
        elif d["method"] == "Browser.close": sys.exit(7)
        w.write(json.dumps({"id": d["id"], "result": out}, separators=(",", ":")).encode() + b"\\0")
'''


class Whole(unittest.TestCase):
    def setUp(self):
        # The simulated remote browser rejects executable trees under /dev
        # and /run, both common locations for an inherited TMPDIR.
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="sbbrowser-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        d, py = self.d, f"#!{sys.executable}\n"
        self.exe = f"{d}/home/.cache/ms-playwright/chrome-1/x/chrome"
        write(self.exe, py + CHROME, 0o755)
        write(os.path.dirname(self.exe) + "/icudtl.dat", "")
        patch = f"{d}/patch"
        write(patch, PATCH % (f"{d}/box", f"{d}/ports"))
        write(f"{d}/ports", "")
        write(f"{d}/side", py + SIDE % (f"{d}/home", LIB, patch), 0o755)
        write(f"{d}/bin/ssh", py + SSH, 0o755)
        write(f"{d}/bin/bwrap", py + BWRAP % patch, 0o755)
        write(f"{d}/bin/passt", "#!/bin/sh\nexec sleep 60\n", 0o755)
        write(f"{d}/project/.git/HEAD", "")
        key = b.kit(self.exe, f"{d}/home")["key"]
        write(f"{d}/home/{b.KITS}/{key}/ready", "")
        self.rooms = f"{d}/run/treehouse-route/browser-rooms.json"
        self.kits = {"oakbox": {key: {"ok": True, "at": time.time(), "until": time.time() + 9, "system": os.path.realpath(b.SYSTEM)}}}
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
             "--remote-debugging-pipe", "--user-data-dir=/tmp/playwright_x", *extra], pass_fds=(cr, aw), stderr=subprocess.PIPE, cwd=self.d + "/project",
            env=dict(os.environ, PATH=f"{self.d}/bin:{os.environ['PATH']}", XDG_RUNTIME_DIR=self.d + "/run",
                     TREEHOUSE_BROWSER_SERVE=self.d + "/side", TREEHOUSE_ROUTE="why", **env))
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

        def ask(method, wait=0, **params):
            self.n += 1
            w.write(json.dumps({"id": self.n, "method": method, "params": params}).encode() + b"\0")
            time.sleep(wait)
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

    def test_only_the_browser_is_marked_to_go_first(self):
        """It once marked every program of the account, the databases and the systemd manager too."""
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        with open(f"/proc/{other.pid}/oom_score_adj") as f:
            before = f.read()
        ask = self.start()
        self.assertEqual(self.side(ask), "there")
        marked, until = [], time.time() + 20
        while not marked and time.time() < until:
            time.sleep(0.5)
            for p in b.family(self.p.pid):
                with contextlib.suppress(OSError), open(f"/proc/{p}/cmdline") as c, open(f"/proc/{p}/oom_score_adj") as f:
                    if "/box/" in c.read() and f.read().strip() == "900":
                        marked.append(p)
        self.assertTrue(marked)
        with open(f"/proc/{other.pid}/oom_score_adj") as f:
            self.assertEqual(f.read(), before)

    def side(self, ask):
        return ask("Browser.getVersion")["side"]

    def test_the_browser_runs_there_and_reaches_the_app_here(self):
        size = 5 << 20      # several times what may be on its way unread

        class App(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * size)

            def log_message(self, *a):
                pass
        ask = self.start(TZ="Asia/Tokyo", http_proxy="http://bob:pw@localhost:1")
        self.assertEqual(ask("Browser.getVersion"), {"side": "there", "tz": "Asia/Tokyo", "proxy": "http://bob:pw@localhost:1"})
        app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        self.assertEqual(ask("get", h="localhost", p=app.server_port)["got"], "ConnectionRefusedError")
        write(self.d + "/ports", str(app.server_port))      # listening now: the very next command knows
        self.assertGreater(ask("get", h="localhost", p=app.server_port)["got"], size)
        write(self.d + "/ports", "")
        self.assertEqual(ask("get", h="localhost", p=app.server_port)["got"], "ConnectionRefusedError")
        with self.assertRaises(EOFError):
            ask("Browser.close")
        self.assertEqual(self.p.wait(5), 7)

    def test_files_go_along_and_come_back(self):
        ask = self.start()
        up = self.d + "/up.txt"
        write(up, "hello")
        # /etc/passwd: a path that exists there too, and that nobody can write
        with open("/etc/passwd") as f:
            self.assertEqual(ask("DOM.setFileInputFiles", files=[up, "/etc/passwd"]), {"read": ["hello", f.read()], "names": ["up.txt", "passwd"]})
        write(up, "changed")
        self.assertEqual(ask("DOM.setFileInputFiles", files=[up])["read"], ["changed"])
        ask("Browser.setDownloadBehavior", downloadPath=self.d + "/dl")
        ask("download")
        with open(self.d + "/dl/g1") as f:
            self.assertEqual(f.read(), "a,b")
        self.assertEqual(self.events[-1]["params"]["filePath"], self.d + "/dl/g1")
        self.assertIn("couldn't be copied", ask("DOM.setFileInputFiles", files=[up + ".gone"])["message"])

    def test_a_test_runner_that_is_busy_or_paused_is_not_a_lost_machine(self):
        ask = self.start()
        self.assertEqual(self.side(ask), "there")
        self.assertEqual(ask("flood", wait=2.5), {})        # 10 MB that nobody reads for twice the time a lost machine gets
        self.assertEqual(len(self.events), 200)
        self.p.send_signal(signal.SIGSTOP)
        time.sleep(2)
        self.p.send_signal(signal.SIGCONT)
        self.assertEqual(self.side(ask), "there")

    def test_a_machine_that_does_not_answer_costs_nothing_but_time(self):
        self.assertEqual(self.side(self.start(FAR="down")), "here")
        with open(self.state) as f:
            self.assertGreater(json.load(f)["away"]["oakbox"]["until"], time.time() + b.FULL_S)
        self.assertEqual(self.side(self.start()), "here")      # it isn't asked again for a while

    def test_a_machine_with_no_place_is_asked_again_soon(self):
        self.assertEqual(self.side(self.start(FAR="full")), "here")
        with open(self.state) as f:
            self.assertLess(json.load(f)["away"]["oakbox"]["until"], time.time() + b.FULL_S + 1)

    def test_a_connection_that_breaks_says_so_and_the_next_browser_starts_here(self):
        ask = self.start()
        self.side(ask)
        kids = subprocess.run(["pgrep", "-P", str(self.p.pid)], capture_output=True, text=True).stdout.split()
        subprocess.run(["kill", "-9", *kids], check=True)
        with self.assertRaises((EOFError, BrokenPipeError)):     # gone before the question, or before the answer
            ask("Browser.getVersion")
        self.assertEqual(self.p.wait(5), 1)
        self.assertIn("run it again", self.p.stderr.read().decode())
        self.assertEqual(self.side(self.start()), "here")

    def test_pages_from_this_machines_disk_are_refused_and_the_project_stays(self):
        ask = self.start()
        self.assertIn("can't open files of this machine", ask("Page.navigate", url="file:///x.html")["message"])
        self.assertEqual(self.side(self.start()), "here")

    def test_a_full_machine_is_left_alone_and_so_is_one_that_is_turned_off(self):
        self.room(1.0)
        self.assertEqual(self.side(self.start()), "here")
        self.room(6.0)
        write(self.d + "/home/.sharedbox/route/browsers-off", "")
        self.assertEqual(self.side(self.start()), "here")


class Decide(unittest.TestCase):
    def why(self, *args):
        try:
            b.looked_at(["/x/chrome", "--headless", "--remote-debugging-pipe", *args])
        except b.No as e:
            return str(e)
        return ""

    def test_what_stays(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.why("--user-data-dir=/tmp/playwright_chromiumdev_profile-x", "--proxy-server=http://localhost:1", "about:blank"), "")
            self.assertIn("folder", self.why(f"--load-extension={d}"))
            self.assertIn("folder", self.why("--log-net-log=/tmp/not-there-yet"))
            self.assertIn("kept", self.why("--user-data-dir=/home/alice/profile"))
            self.assertIn("page", self.why("https://example.net"))
            write(d + "/playwright-x/Default", "")
            self.assertIn("saved", self.why(f"--user-data-dir={d}/playwright-x"))
            write(d + "/a.wav", "x")
            args, files = b.looked_at(["c", "--headless", "--remote-debugging-pipe", f"--use-file-for-fake-audio-capture={d}/a.wav%noloop"])
            self.assertEqual((args[-1], files), (f"--use-file-for-fake-audio-capture={b.BOX}/up/0/a.wav%noloop", {d + "/a.wav": "up/0/a.wav"}))

    def test_a_download_lands_only_in_a_folder_the_test_named(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(d + "/dl")
            write(d + "/secret", "mine")
            os.symlink(d + "/secret", d + "/dl/link")

            def save(n, name):
                b.save_download([d + "/dl"], json.dumps({"d": n, "n": name, "first": True}).encode() + b"\nx")
            save(0, "report.csv")
            for n, name in ((0, "../out"), (0, d + "/out"), (0, ".."), (0, ""), (0, "a/b"), (1, "x"), (-1, "x"), (True, "x"), (0, None), (0, "link")):
                with self.assertRaises((OSError, ValueError)):
                    save(n, name)
            self.assertEqual((sorted(os.listdir(d)), sorted(os.listdir(d + "/dl"))), (["dl", "secret"], ["link", "report.csv"]))
            with open(d + "/secret") as f:
                self.assertEqual(f.read(), "mine")

    def test_time_zone(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(b.time_zone(d + "/none"), "UTC")
            os.symlink("/etc/zoneinfo/America/St_Johns", d + "/l")
            self.assertEqual(b.time_zone(d + "/l"), "America/St_Johns")
            write(d + "/f", "TZif")
            self.assertRaises(b.No, b.time_zone, d + "/f")

    def test_a_screen_that_is_not_there(self):
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(f"\0/tmp/.X11-unix/X{os.getpid()}")
            s.listen()
            self.assertEqual([b.dead_display(x) for x in ("", f":{os.getpid()}", f":{os.getpid()}.0", ":98765432", "nope:1")],
                             [False, False, False, True, True])

    def test_ports_that_listen_here(self):
        with socket.create_server(("127.0.0.1", 0)) as one, socket.create_server(("::1", 0), family=socket.AF_INET6) as six, \
                socket.create_server(("", 0)) as every, socket.create_server(("127.0.0.1", 0)) as gone:
            gone.close()
            got = b.listening()
            for want in ([4, "127.0.0.1", one.getsockname()[1]], [6, "::1", six.getsockname()[1]], [4, "0.0.0.0", every.getsockname()[1]]):
                self.assertIn(want, got)
            self.assertNotIn(one.getsockname()[1] + 100000, [p for _, _, p in got])

    def test_which_machine(self):
        def row(n, score, here=False):
            return {"name": n, "here": here, "ok": True, "score": score}
        rows, ok = [row("a", 1, True), row("b", 9), row("c", 5)], {"ok": True, "at": 1e6, "until": 1e6 + 9, "system": "s"}
        self.assertEqual(b.choose(rows, {"b": {"k": ok}, "c": {"k": ok}}, {}, "k", 1e6 + 1, "s")[0]["name"], "b")
        best, get = b.choose(rows, {"b": {"k": dict(ok, ok=False)}}, {}, "k", 1e6 + 1, "s")
        self.assertEqual((best, [r["name"] for r in get]), (None, ["c"]))
        self.assertEqual(b.choose(rows, {"b": {"k": ok}, "c": {"k": ok}}, {"b": {"until": 1e6 + 9}}, "k", 1e6 + 1, "s")[0]["name"], "c")
        self.assertIsNone(b.choose(rows, {"b": {"k": ok}}, {}, "k", 1e6 + 1, "after an update")[0])
        best, get = b.choose(rows, {"b": {"k": ok}, "c": {"k": dict(ok, ok=False)}}, {}, "k", 1e6 + 99, "s")
        self.assertEqual((best["name"], [r["name"] for r in get]), ("b", ["b", "c"]))      # used while it is checked again
        self.assertIsNone(b.choose([row("a", 9.5, True), row("b", 9)], {"b": {"k": ok}}, {}, "k", 1e6 + 1, "s")[0])

    def test_room_is_left_for_the_machines_own_work(self):
        gb = 1 << 30
        for running, load, cores, total, free, want in (
                ([], 1.0, 8, 16, 9, True), ([], 5.5, 8, 16, 9, False), ([], 0, 8, 16, 4.5, False), ([], 0, 2, 16, 9, True), ([], 0.5, 2, 16, 9, False),
                ([(5, 0)] * 7, 1.0, 8, 64, 60, False),             # seven that started a moment ago: the load doesn't show them
                ([(900, 0)] * 7, 1.0, 8, 64, 60, True),
                ([(900, 0)] * 4, 1.0, 8, 16, 8, False)):           # they will want memory still
            self.assertEqual(b.room(running, load, cores, total * gb, free * gb), want, (running, load, cores, free))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "CONF", d + "/c"):
            self.assertEqual([b.limit(12, 15 * gb), b.limit(8, 31 * gb), b.limit(1, 4 * gb)], [4, 4, 1])
            write(d + "/c", "BROWSER_SLOTS=auto\nBROWSER_SLOTS=9\n")
            self.assertEqual([b.limit(12, 15 * gb), b.limit(2, 64 * gb)], [4, 9])

    def test_a_request_cannot_mount_over_the_system(self):
        h = {"v": b.PROTO, "key": "0" * 16, "exe": "/home/alice/.cache/x/chrome", "dir": "/home/alice/.cache/x", "home": "/home/alice",
             "fonts": [".fonts"], "user": "alice", "host": "birchbox", "args": ["--headless"], "env": {"TZ": "UTC"}, "hosts": "", "dns": ""}
        self.assertTrue(b.fine(h))
        for k, v in (("dir", "/etc/x"), ("dir", "/home/alice/../../etc"), ("key", "../x"), ("fonts", ["/etc"]), ("v", 9), ("exe", "/bin/sh"), ("env", {"LD_PRELOAD": "x"})):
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
