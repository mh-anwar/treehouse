"""Does this machine work the way an agent finds it? Tried as each account, with the PATH an agent gets, not the longer one of a
person's shell: an update can leave a tool on the machine that no agent finds any more, and every other check still says fine.

    box check            try it now, as this account (--json)
    box _agent-check     the same for the janitor: after a treehouse update, while nothing else is going on (`due`)

Each thing is really used, never only looked for: every tool starts, Node runs a line, a browser with its protection on
opens a page and a click arrives, T3 answers, a private screen shows a window that takes a click. Three answers: "ok",
"failed" and "not-tried" with the reason, so nothing reads as working that nobody tried. What fails goes to the list of
problems (lib/sharedbox-health, lib/sbproblems.py) and is tried again every AGAIN hours, so it closes by itself once fixed.
Stdlib only.
"""

import concurrent.futures
import fcntl
import http.server
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time

PLAIN = "{home}/.local/bin:/usr/local/bin:/usr/bin:/bin"      # what T3's service gives agents (lib/sbboxt3.py)
STATE = "agent-check.json"  # root's: {"accounts": {name: {version, ts, results, error?}}}
AGAIN = 6 * 3600
ROOM = 1500 << 20           # a browser on a machine with less free memory than this would push somebody's work out
STATES = ("ok", "failed", "not-tried")
ASK = {"java": "-version", "go": "version", "tmux": "-V", "xvfb-run": "--help", "box": "help", "Xvfb": "-help", "adb": "version",
       "xxd": "-v"}       # the rest answers --version
WORDS = {"node": "Node", "browser": "a browser", "t3": "T3", "screen": "a private screen"}
NAME_RE = re.compile(r"[a-zA-Z0-9][a-z0-9._+-]{0,39}")
PAGE = (b"<!doctype html><title>check</title><body style='margin:0'><button id='b' style='position:fixed;inset:0;width:100%;"
        b"height:100%' onclick=\"document.title='clicked';fetch('/clicked')\">Press</button>")


def item(name, state, detail=""):
    return {"name": name, "state": state, "detail": " ".join(str(detail).split())[:300]}


def label(name):
    return WORDS.get(name, name)


def plain_env(home, user, uid):
    """An agent's environment before any shell setup: the PATH line of this account's own T3 service, if it has one."""
    path = PLAIN.format(home=home)
    try:
        with open(os.path.join(home, ".config", "systemd", "user", "sb-t3.service")) as f:
            m = re.search(r"^Environment=PATH=(\S+)$", f.read(), re.M)
            path = m[1].replace("%h", home) if m else path
    except OSError:
        pass
    return {"HOME": home, "USER": user, "LOGNAME": user, "PATH": path, "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": f"/run/user/{uid}"}


def from_shell(argv):
    """The same command started by a shell that has the agent's environment. /usr/bin answers by the PATH of whoever asks,
    and until a program has started that is this check's own PATH, not the one it was given."""
    return ["/bin/sh", "-c", 'exec "$@"', "sh", *argv]


def run(argv, env, timeout=30):
    """(exit code, output) of a program an agent would start; -1 when it doesn't start or doesn't end."""
    try:
        r = subprocess.run(from_shell(argv), env=env, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, cwd=env["HOME"])
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, f"no answer in {timeout} seconds"
    except OSError as e:
        return -1, str(e)


def find(name, env):
    """Where a shell with this environment finds a program."""
    rc, out = run(["/bin/sh", "-c", 'command -v "$1"', "sh", name], env)
    return out.splitlines()[0] if rc == 0 and out else ""


def tool(name, env):
    if not find(name, env):
        return item(name, "failed", "an agent's PATH doesn't have it")
    rc, out = run([name, ASK.get(name, "--version")], env)
    return item(name, "ok") if rc == 0 else item(name, "failed", f"it doesn't start: {out.splitlines()[-1] if out else f'exit {rc}'}")


def node(env):
    if not find("node", env):
        return item("node", "failed", "an agent's PATH doesn't have it")
    rc, out = run(["node", "-e", "console.log(6 * 7)"], env)
    return item("node", "ok") if (rc, out) == (0, "42") else item("node", "failed", f"it doesn't run a program: {out[-200:]}")


# ---------- a page to press ----------

class Site:
    """One page on this machine, and whether its button was pressed."""

    def __enter__(self):
        site = self
        self.clicked = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/clicked":
                    site.clicked.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(PAGE)))
                self.end_headers()
                self.wfile.write(PAGE)

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


class Pipe:
    """A browser driven over two pipes (Chrome's remote-debugging-pipe): no port another account could reach."""

    def __init__(self, argv, env, log):
        to_r, self.w = os.pipe()
        self.r, from_w = os.pipe()

        def fds():
            a, b = (fcntl.fcntl(f, fcntl.F_DUPFD, 100) for f in (to_r, from_w))
            os.dup2(a, 3)
            os.dup2(b, 4)
        self.p = subprocess.Popen(from_shell(argv), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=fds, pass_fds=(3, 4),
                                  start_new_session=True, cwd=env["HOME"])
        os.close(to_r)
        os.close(from_w)
        self.n, self.buf = 0, b""

    def ask(self, method, session=None, timeout=30, **params):
        self.n += 1
        m = {"id": self.n, "method": method, "params": params} | ({"sessionId": session} if session else {})
        os.write(self.w, json.dumps(m).encode() + b"\0")
        end = time.monotonic() + timeout
        while True:
            while b"\0" in self.buf:
                raw, _, self.buf = self.buf.partition(b"\0")
                a = json.loads(raw)
                if a.get("id") == self.n:
                    if a.get("error"):
                        raise RuntimeError(a["error"].get("message"))
                    return a["result"]
            if not select.select([self.r], [], [], max(0, end - time.monotonic()))[0]:
                raise RuntimeError(f"it didn't answer in {timeout} seconds")
            d = os.read(self.r, 1 << 16)
            if not d:
                raise RuntimeError("it ended by itself")
            self.buf += d

    def close(self):
        for f in (self.r, self.w):
            os.close(f)
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(self.p.pid, 9)
        except OSError:
            pass
        self.p.wait()


def protected(pid):
    """Does a page of this browser run behind its system-call filter?"""
    for n in os.listdir("/proc"):
        if not n.isdigit():
            continue
        try:
            with open(f"/proc/{n}/cmdline") as f:
                if "--type=renderer" not in f.read():
                    continue
            if os.getpgid(int(n)) != pid:
                continue
            with open(f"/proc/{n}/status") as f:
                if re.search(r"^Seccomp:\s*2$", f.read(), re.M):
                    return True
        except OSError:
            continue
    return False


def a_browser(home, env):
    """The machine's browser, else the newest one Playwright installed for this account."""
    b = find("chromium", env)
    base = os.path.join(home, ".cache", "ms-playwright")
    own = []
    for d in os.listdir(base) if os.path.isdir(base) else []:
        m = re.fullmatch(r"chromium-(\d+)", d)
        exe = os.path.join(base, d, "chrome-linux64", "chrome")
        if m and os.access(exe, os.X_OK):
            own.append((int(m[1]), exe))
    return b or (max(own)[1] if own else "")


def browser(home, env):
    exe = a_browser(home, env)
    if not exe:
        return item("browser", "not-tried", "no browser is installed")
    with tempfile.TemporaryDirectory(prefix="treehouse-check-", ignore_cleanup_errors=True) as tmp, Site() as site, \
            open(os.path.join(tmp, "log"), "w+") as log:
        p = Pipe([exe, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={tmp}/profile", "--no-first-run",
                  "--window-size=800,600", "about:blank"], env, log)
        try:
            t = p.ask("Target.createTarget", url=site.url)["targetId"]
            s = p.ask("Target.attachToTarget", targetId=t, flatten=True)["sessionId"]
            for _ in range(100):
                if p.ask("Runtime.evaluate", s, expression="!!document.getElementById('b')&&document.readyState==='complete'")[
                        "result"].get("value"):
                    break
                time.sleep(0.1)
            else:
                return item("browser", "failed", "it starts, but doesn't open a page")
            safe = protected(p.p.pid)
            for kind in ("mousePressed", "mouseReleased"):
                p.ask("Input.dispatchMouseEvent", s, type=kind, x=200, y=200, button="left", clickCount=1)
            if not site.clicked.wait(10):
                return item("browser", "failed", "it opens a page, but a click doesn't arrive")
            return item("browser", "ok") if safe else item("browser", "failed", "it works, but without its protection (sandbox)")
        except (RuntimeError, OSError, ValueError, KeyError) as e:
            log.seek(0)
            why = [ln for ln in log.read().splitlines() if re.search(r"FATAL|sandbox|error while loading", ln)]
            return item("browser", "failed", f"it doesn't start: {why[0] if why else e}")
        finally:
            p.close()


def screen(home, env, box):
    """`box screen` as an agent uses it: a window appears, and a click in it arrives in the program."""
    if not (find("Xvnc", env) and find("jwm", env)):
        return item("screen", "not-tried", "its programs aren't installed (box install tigervnc jwm)")
    exe = a_browser(home, env)
    if not exe:
        return item("screen", "not-tried", "no browser is installed to show on it")
    name = f"check{os.getpid()}"

    def ask(*a, timeout=60):
        rc, out = run([*box, "screen", *a[:1], "--json", "--screen", name, *a[1:]], env, timeout)
        try:
            return json.loads(out.splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": out[-200:] or f"exit {rc}"}
    with Site() as site:
        try:
            r = ask("run", "--", exe, f"--app={site.url}")
            if r.get("error") or not r.get("started"):
                return item("screen", "failed", r.get("error") or f"a program's window didn't appear: {r.get('output')}")
            w = r["windows"][0]
            for _ in range(5):          # a page can still be loading when its window is there
                ask("click", str(w["x"] + w["w"] // 2), str(w["y"] + w["h"] // 2))
                if site.clicked.wait(3):
                    return item("screen", "ok")
            return item("screen", "failed", "a program's window appears, but a click doesn't arrive")
        finally:
            ask("stop")


def check(home, user, uid, tools, t3, box):
    """Everything, as this account. tools: what the rules promise agents; t3: () -> an item; box: how to start `box`."""
    env = plain_env(home, user, uid)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        out = list(pool.map(lambda n: tool(n, env), sorted({t for t in tools if NAME_RE.fullmatch(t)} - {"node"})))
    out.append(node(env))
    for name, f in (("browser", lambda: browser(home, env)), ("screen", lambda: screen(home, env, box)), ("t3", t3)):
        try:
            out.append(f())
        except Exception as e:  # noqa: BLE001 - a check that breaks is not one that passed
            out.append(item(name, "not-tried", f"the check itself failed ({type(e).__name__}: {e})"))
    return out


def text(results):
    ok = [label(r["name"]) for r in results if r["state"] == "ok"]
    out = [f"Doesn't work: {label(r['name'])}: {r['detail']}" for r in results if r["state"] == "failed"]
    out += [f"Not tried: {label(r['name'])}: {r['detail']}" for r in results if r["state"] == "not-tried"]
    return "\n".join(out + ([f"Tried, and works: {', '.join(ok)}"] if ok else []))


# ---------- the machine's side (root: lib/sharedbox-janitor's tick, lib/sharedbox-health) ----------

def valid(rep):
    """An account's reply: the right shape and sizes, whatever it sent."""
    r = rep.get("results") if isinstance(rep, dict) else None
    return isinstance(r, list) and 0 < len(r) <= 80 and all(
        isinstance(x, dict) and set(x) == {"name", "state", "detail"} and x["state"] in STATES and isinstance(x["name"], str)
        and NAME_RE.fullmatch(x["name"]) and isinstance(x["detail"], str) and len(x["detail"]) <= 300 for x in r)


def due(state, accounts, version, now):
    """The accounts to check: never with this version yet, or something failed and it's time to look again."""
    recs = state.get("accounts") or {}
    out = []
    for name in accounts:
        r = recs.get(name) or {}
        failed = r.get("error") or any(x["state"] == "failed" for x in r.get("results") or [])
        if r.get("version") != version or failed and now - float(r.get("ts") or 0) >= AGAIN:
            out.append(name)
    return out


def free_memory():
    try:
        with open("/proc/meminfo") as f:
            return next(int(ln.split()[1]) * 1024 for ln in f if ln.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError):
        return 0


def problems(state):
    """What the hourly health check reports: one line for each thing that fails, whichever accounts it fails for."""
    by = {}
    for name, r in sorted((state.get("accounts") or {}).items()):
        for x in r.get("results") or []:
            if x["state"] == "failed":
                by.setdefault(x["name"], []).append((name, x["detail"]))
    return [f"agents can't use {label(n)} (as {', '.join(a for a, _ in rows)}): {rows[0][1]}" for n, rows in sorted(by.items())]


def box_command():
    return [sys.executable, "-I", os.path.join(os.path.dirname(os.path.realpath(__file__)), "box")]
