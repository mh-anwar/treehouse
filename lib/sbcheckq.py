"""The check queue's logic (lib/sharedbox-checkq runs it as root): which processes are heavy checks, and who runs next.

Dozens of agents each starting a full type check, test suite or build at the same moment froze machines (load
100-260 on 8 cores, the memory guard stopping half of them, agents rerunning what was stopped). Asking agents to
use `heavy` wasn't enough: over two weeks ~12% of checks went through it. So the queue is automatic: every new
program is classified when it starts (exec), and a check that would exceed CHECK_SLOTS on the machine is paused
right there, before it does any work, and resumed when a slot frees. Its stderr gets one line saying so.

A check is the top process of a test run, type check, lint or build (vitest, jest, mocha, playwright test, tsc,
tsgo, eslint, next/vite/webpack build, bun test, pytest, python -m unittest, cargo build/test/check/clippy/nextest/
bench, go build/test/vet) or anything started with `heavy`. Watch modes, dev servers, --version/--help are not.
Processes started by a check (vitest's workers, cargo's rustc) are part of it. Containers have their own queue
(bin/sharedbox-docker), system accounts and TREEHOUSE_CHECKQ=off are left alone.

A slot stands for two cores (CHECK_SLOTS=auto). A check that will use many takes several (weight: cargo, go, a whole
vitest suite, `-j 8`), at most half of them. Nix builds, VMs and job containers can't be paused halfway (a VM test's
own timeouts would fail it), so they aren't: the cores they really use are measured and taken off the slots, at most
half of them, so checks always go on.

Stdlib only; no I/O except the small /proc readers at the bottom, which take the proc root as an argument.
"""

import os
import re
import sys

if __name__ == "__main__":  # python -I leaves this folder out
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sbcheckfair as fair

# argv[0] basenames that run scripts: the script decides what it is
SCRIPT_RUNNERS = re.compile(r"^(node|nodejs|node\d+|bun|deno)$")
NODE_OPTS_WITH_VALUE = {"-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions",
                        "--env-file", "--input-type", "--title"}
PYTHON = re.compile(r"^python(\d(\.\d+)?)?$")
NEVER = {"--version", "-v", "-V", "--help", "-h", "--init", "--showConfig", "--listFiles", "--list"}
WATCH = {"--watch", "-w", "--watchAll", "--ui", "serve", "dev", "watch", "start", "preview", "--serve"}
# script basename (without .js/.mjs/.cjs) -> (label, subcommand needed or None)
JS_TOOLS = {
    "vitest": ("vitest", None), "jest": ("jest", None), "jest-cli": ("jest", None), "mocha": ("mocha", None),
    "_mocha": ("mocha", None), "tsc": ("tsc", None), "tsgo": ("tsgo", None), "eslint": ("eslint", None),
    "playwright": ("playwright", "test"), "next": ("next build", "build"), "vite": ("vite build", "build"),
    "webpack": ("webpack", None), "webpack-cli": ("webpack", None), "nx": ("nx", None), "turbo": ("turbo", None),
}
# paths inside packages that are the CLI itself (node_modules/<pkg>/<path>)
JS_PATHS = [
    (re.compile(r"/vitest/(vitest\.mjs|dist/cli)"), "vitest", None),
    (re.compile(r"/jest(-cli)?/bin/jest"), "jest", None),
    (re.compile(r"/typescript/bin/tsc$"), "tsc", None),
    (re.compile(r"/@typescript/native-preview/bin/tsgo"), "tsgo", None),
    (re.compile(r"/eslint/bin/eslint"), "eslint", None),
    (re.compile(r"/@playwright/test/cli\.js$|/playwright(-core)?/cli\.js$"), "playwright", "test"),
    (re.compile(r"/next/dist/bin/next$"), "next build", "build"),
    (re.compile(r"/vite/bin/vite\.js$"), "vite build", "build"),
    (re.compile(r"/mocha/bin/(_)?mocha"), "mocha", None),
]
NATIVE = {
    "tsgo": ("tsgo", None),
    "cargo": ("cargo", {"build", "b", "test", "t", "check", "c", "clippy", "nextest", "bench"}),
    "go": ("go", {"build", "test", "vet"}),
    "pytest": ("pytest", None), "py.test": ("pytest", None),
}


def _script(args):
    """First argument after an interpreter's own options: the script (or None)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return (i + 1, args[i + 1]) if i + 1 < len(args) else (None, None)
        if a in NODE_OPTS_WITH_VALUE:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return i, a
    return None, None


def _quiet(rest):
    return any(a in NEVER for a in rest[:6])


def _watching(rest):
    return any(a in WATCH or a.startswith("--watch") for a in rest)


def classify(argv, env=None, pid=None):
    """A label ("vitest", "cargo test", ...) when argv starts a heavy check, else None. env: the process's
    environment as a dict, when known (TREEHOUSE_CHECKQ=job marks anything as a check, =off as none). `heavy` marks one
    process, job:PID: everything it starts inherits the mark, and what detaches from it (Chromium's crash handlers) is no
    check of its own. Counted as one, it held a slot and the next were paused, which hung the browsers they belong to."""
    env = env or {}
    mark = str(env.get("TREEHOUSE_CHECKQ") or "").lower()
    if mark == "off":
        return None
    if mark == "job" or (pid and mark == f"job:{pid}"):
        if argv and os.path.basename(argv[0]) == "systemd-run":
            return None     # it holds a connection to systemd that a pause would break; what it becomes is the check
        cmd = argv[argv.index("heavy") + 1:] if "heavy" in argv else []   # bin/sharedbox-heavy: ... heavy CMD ARGS
        return "heavy " + os.path.basename((cmd or argv)[0]) if argv else "heavy"
    if not argv:
        return None
    exe = os.path.basename(argv[0])
    args = argv[1:]
    if SCRIPT_RUNNERS.match(exe):
        if exe == "bun" and args[:1] == ["test"]:
            return None if _watching(args[1:]) else "bun test"
        i, script = _script(args)
        if script is None:
            return None
        rest = args[i + 1:]
        if _quiet(rest):
            return None
        hit = None
        for rx, label, sub in JS_PATHS:
            if rx.search(script):
                hit = (label, sub)
                break
        if not hit:
            base = re.sub(r"\.(c|m)?js$", "", os.path.basename(script))
            hit = JS_TOOLS.get(base)
        if not hit:
            return None
        label, sub = hit
        if sub is not None:
            first = next((a for a in rest if not a.startswith("-")), None)
            return label if first == sub else None
        if _watching(rest):
            return None
        if label == "vitest" and rest[:1] and rest[0] in ("bench", "list", "init"):
            return None
        return label
    if PYTHON.match(exe):
        i = 0    # only Python's own -m: what follows a script's name is the script's
        while i < len(args) and args[i].startswith("-") and args[i] != "-m" and not args[i].startswith("-c"):
            i += 2 if args[i] in ("-X", "-W") else 1
        if args[i:i + 1] == ["-m"]:
            mod = args[i + 1] if i + 1 < len(args) else ""
            rest = args[i + 2:]
            if mod in ("pytest", "unittest") and not _quiet(rest) and "--collect-only" not in rest:
                return mod
            return None
        i, script = _script(args)
        if script and os.path.basename(script) in ("pytest", "py.test") and not _quiet(args[i + 1:]):
            return "pytest"
        return None
    if exe in NATIVE:
        label, subs = NATIVE[exe]
        if _quiet(args):
            return None
        if subs is None:
            return None if _watching(args) else label
        first = next((a for a in args if not a.startswith("-") and not a.startswith("+")), None)
        if first in subs and not _watching(args):
            if exe == "cargo" and first == "nextest" and "run" not in args:
                return None
            return f"{label} {first}"
    return None


MANY = {"cargo build", "cargo b", "cargo test", "cargo t", "cargo check", "cargo c", "cargo clippy", "cargo nextest",
        "cargo bench", "go build", "go test", "go vet", "next build", "webpack", "turbo", "nx"}
SUITES = {"vitest", "jest", "playwright"}   # many workers for a whole suite, one or two for a few named files
JOBS_FLAG = re.compile(r"^(?:-j|-n|-p|--jobs|--numprocesses|--maxWorkers|--max-workers|--workers|--threads"
                       r"|--test-threads|--parallel|--concurrency)(?:=?(\d+%?|auto))?$")


def threads(argv, what, ncpu):
    """How many cores a check will keep busy: what its own flags say, else the tool's habit."""
    args = argv[1:]
    named = False
    for i, a in enumerate(args):
        m = JOBS_FLAG.match(a)
        if m and not (a.startswith("-p") and what not in ("go build", "go test", "go vet")) \
                and not (a.startswith("-n") and what != "pytest"):
            v = m.group(1) or (args[i + 1] if i + 1 < len(args) else "")
            if v == "auto":
                return ncpu
            if re.fullmatch(r"\d+%", v):
                return max(1, ncpu * int(v[:-1]) // 100)
            if v.isdigit() and int(v):
                return min(ncpu, int(v))
        if i and re.search(r"\.(test|spec)\.[cm]?[jt]sx?$|_test\.", a):
            named = True
    if what in ("vitest", "jest") and "--runInBand" in args or "-i" in args and what == "jest":
        return 1
    if what in MANY or (what in SUITES and not named):
        return ncpu
    return 2


def weight(argv, what, ncpu, n_slots):
    """The slots a check takes: its cores in slots of ncpu / n_slots cores each, at least 1, at most half of all
    (one build never shuts everyone else out)."""
    if not n_slots or not ncpu:
        return 1
    if what.startswith("heavy ") and "heavy" in argv:   # bin/sharedbox-heavy: ... bash -c '...' heavy CMD ARGS
        argv = argv[argv.index("heavy") + 1:]
        what = classify(argv) or what
    return max(1, min(n_slots // 2, round(threads(argv, what, ncpu) * n_slots / ncpu)))


# package.json scripts agents run as `npm test`, `pnpm run typecheck`, `bun run lint`...
PM = {"npm", "pnpm", "yarn", "bun"}
SCRIPT_KIND = [(re.compile(r"^(typecheck|type-check|types|tsc|check-types|lint|eslint)(:.*)?$"), "pure"),
               (re.compile(r"^(test|tests|unit|vitest|jest|e2e|check|ci|verify)(:.*)?$"), "test")]


def kind(argv):
    """How a command given to `heavy` may move to another machine:
      "pure"  type checks and lints that change no file: move by themselves when this machine's queue is full;
      "test"  test runs: only with `heavy --anywhere` (they may need this machine's databases or servers);
      None    everything else (builds write output here; data jobs, servers): always here."""
    if not argv:
        return None
    exe = os.path.basename(argv[0])
    args = argv[1:]
    if exe in ("npx", "pnpx", "bunx") or (exe in PM and args[:1] in (["exec"], ["dlx"], ["x"])):
        rest = args[1:] if exe in PM else args
        while rest and rest[0].startswith("-"):   # npx -y tsc ...: options before the tool's name
            rest = rest[1:]
        if not rest:
            return None
        argv = ["node", f"/node_modules/.bin/{os.path.basename(rest[0])}", *rest[1:]]
    elif exe in PM:
        rest = args[1:] if args[:1] == ["run"] else args
        name = rest[0] if rest else ""
        if "--fix" in rest or "--write" in rest:
            return None
        for rx, k in SCRIPT_KIND:
            if rx.match(name):
                return k
        return None
    label = classify(argv)
    if label in ("tsc", "tsgo"):
        return "pure" if ("--noEmit" in argv or "--noemit" in argv) else None
    if label == "eslint":
        return None if "--fix" in argv else "pure"
    if label in ("cargo check", "cargo c", "cargo clippy", "go vet"):
        return "pure"
    if label in ("vitest", "jest", "mocha", "playwright", "bun test", "pytest", "unittest", "cargo test", "cargo t",
                 "cargo nextest", "go test"):
        return "test"
    return None


def script_kind(argv):
    """kind(), and for `sh -c "..."` a test run when one of its commands is one (`heavy --anywhere -- sh -c 'pytest; tail log'`)."""
    if len(argv) != 3 or os.path.basename(argv[0]) not in ("sh", "bash") or argv[1] != "-c":
        return kind(argv)
    import shlex
    try:
        lex = shlex.shlex(argv[2].replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return None
    parts, cur = [], []
    for w in [*words, ";"]:
        if w and set(w) <= set("();<>|&"):
            parts.append(cur)
            cur = []
        else:
            cur.append(w)
    return "test" if any(p and kind(p) == "test" for p in parts) else None


def overloaded():
    """More runnable work than cores, for a while: a full machine whatever its queue says (agents run much that isn't a check)."""
    try:
        one, five, _ = os.getloadavg()
    except OSError:
        return False
    return min(one, five) >= OVERLOAD * (os.cpu_count() or 1)


OVERLOAD = 1.25


def default_slots(ncpu):
    """CHECK_SLOTS=auto: half the cores, at least 2 (a 4-core machine still runs a check and a build at once)."""
    return max(2, (ncpu or 2) // 2)


def slots(cfg, ncpu):
    v = str(cfg.get("CHECK_SLOTS") or "auto").strip().lower()
    if v.isdigit():
        return int(v)
    return default_slots(ncpu)


class Queue:
    """Running and waiting checks. Times are monotonic seconds; pids are ints. The daemon calls add() on exec,
    gone() on exit, admit() every second. Only a new arrival can be stopped."""

    def __init__(self, n_slots, hold_max_s=1800, *, mode="report", headroom=False, difference=None):
        self.slots = n_slots
        self.hold_max = hold_max_s
        self.running = {}   # pid -> {"uid", "what", "since", "w": slots it takes}
        self.waiting = {}
        self.others = 0     # slots' worth of cores that Nix builds, VMs and job containers use now (measured)

        self.mode = mode if mode in ("off", "on") else "report"
        self.headroom = headroom and self.mode != "off"
        self.boosted, self.aged = {}, {}
        self.recent, self.durations = {}, {}
        self.comparison = {"decisions": 0, "different": 0}
        self.difference = difference
        self._blocked = None

    def counted(self, now):
        """Running checks that still hold a slot (a check counts for hold_max at most: long builds, misread
        watchers and hung runs can't block the queue forever)."""
        return [p for p, r in self.running.items() if now - r["since"] < self.hold_max]

    def used(self, now):
        """Slots taken: the running checks' weights, plus the jobs that can't be paused (at most half)."""
        return sum(self.running[p].get("w", 1) for p in self.counted(now)) + min(self.others, self.slots // 2)

    def fits(self, w, now):
        """A check that is wider than what is left waits, unless no check runs at all: one always goes on."""
        return not self.slots or not self.counted(now) or self.used(now) + w <= self.slots

    def tracked(self, pid):
        return pid in self.running or pid in self.waiting

    def add(self, pid, uid, what, now, w=1, *, interactive=False, frees=0, priority="normal"):
        """Charge a launch on entry, before the command or any workers start."""
        if self.tracked(pid):
            return "run" if pid in self.running else "wait"
        rec = {"uid": uid, "what": what, "since": now, "w": w, "interactive": interactive, "ticket": (now, pid),
               "frees": fair.frees_count(frees), "skips": 0,
               "priority": {"low": 0, "normal": 1, "high": 2, "urgent": 3}.get(priority, 1)}
        if interactive and self.headroom:
            self.recent[uid] = now
        if not self.slots or (not self.waiting and self.fits(w, now) and not self._hold_new(rec, now)):
            self.running[pid] = rec
            return "run"
        self.waiting[pid] = rec
        return "wait"

    def _hold(self, rec, now):
        if not self.headroom or not self.counted(now):
            return False
        expected = self.durations.get((rec["uid"], rec["w"]), 0)
        return fair.hold_last(rec, now, self.slots - self.used(now), self.recent, expected)

    def gone(self, pid, now):
        rec = self.running.pop(pid, None)
        if rec and (self.mode == "on" or self.headroom) and not rec["interactive"]:
            self.durations[rec["uid"], rec["w"]] = now - rec["since"]
        self.waiting.pop(pid, None)
        return self.admit(now)

    def release(self, pid, now):
        """A waiting check that must run now anyway (it was sent a signal to stop): counts as running."""
        rec = self.waiting.pop(pid, None)
        if rec:
            rec["since"] = now
            self.running[pid] = rec

    def _compare(self, before, after, reason):
        self.comparison["decisions"] += 1
        if before is after:
            return
        self.comparison["different"] += 1
        self.comparison[reason] = self.comparison.get(reason, 0) + 1
        if self.difference:
            self.difference(reason, before, after)

    def _hold_new(self, rec, now):
        if not self._hold(rec, now):
            return False
        if self.mode == "report":
            self._compare(rec, None, "headroom")
        return self.mode == "on"

    def _next(self, now):
        running = [self.running[p] for p in self.counted(now)]
        if self.mode != "on":
            busy = {}
            for r in running:
                busy[r["uid"]] = busy.get(r["uid"], 0) + 1
            old = min(self.waiting, key=lambda p: (busy.get(self.waiting[p]["uid"], 0), self.waiting[p]["since"], p))
            if self.mode == "off":
                return old, False, "order", old
        head, boost, reason = fair.choose(self.waiting, running, now, self.boosted, self.aged)
        if self._hold(self.waiting[head], now):
            pid, reason = None, "headroom"
        else:
            pid, reason = fair.rank(self.waiting, head, reason)
        if self.mode == "report":
            before, after = self.waiting[old], self.waiting.get(pid)
            if not self.fits(before["w"], now):
                before = None
            if after and not self.fits(after["w"], now):
                after = None
            # Count one comparison per actual grant, or once while a wide head blocks.
            decision = (old, pid)
            if before or (after and self._blocked != decision):
                self._compare(before, after, reason)
            self._blocked = None if before else decision
            return old, boost and old == pid, reason if old == pid else "order", old
        return pid, boost, reason, head

    def admit(self, now):
        """Charge each grant before picking again, including grants awaiting SIGCONT."""
        out = []
        while self.waiting:
            if self.counted(now) and self.used(now) >= self.slots:
                break
            pid, boost, reason, head = self._next(now)
            if pid is None or not self.fits(self.waiting[pid]["w"], now):
                break
            rec = self.waiting.pop(pid)
            if head != pid:
                # The selected check consumed the earlier place. Keeping it would buy a second turn.
                self.waiting[head]["ticket"] = rec["ticket"]
            if boost:
                self.boosted[rec["uid"]] = now
            if reason == "age":
                self.aged[rec["uid"]] = now
            if reason == "plan":
                for p, r in self.waiting.items():
                    if fair.same_share(r, rec) and (r["since"], p) < (rec["since"], pid):
                        r["skips"] += 1
            rec["waited"] = now - rec["since"]
            rec["since"] = now
            self.running[pid] = rec
            out.append(pid)
        return out

    def position(self, pid):
        order = sorted(self.waiting, key=lambda p: (self.waiting[p]["since"], p))
        return order.index(pid) + 1 if pid in self.waiting else 0

    def next_free(self, now):
        """Conservative estimate for optional overflow. Unknown or overdue means no evidence to move."""
        if self.mode != "on":
            return 0
        remaining = []
        for pid in self.counted(now):
            r = self.running[pid]
            duration = 0 if r["interactive"] else self.durations.get((r["uid"], r["w"]), 0)
            remaining.append(min(duration, self.hold_max) - (now - r["since"]))
        return max(0, int(min(remaining, default=0)))

    def snapshot(self, now):
        """Public totals, also on machines with no other accounts yet."""
        return {"slots": self.slots, "running": len(self.running), "waiting": len(self.waiting),
                "holding": self.used(now), "others": self.others, "mode": self.mode,
                "comparison": dict(self.comparison), "headroom": self.headroom, "next_s": self.next_free(now)}

    def wait_reason(self, pid, now, free=None):
        rec = self.waiting[pid]
        if free is None:
            free = max(0, self.slots - self.used(now))
        if rec["w"] > free:
            if rec["w"] == 1:
                return "Your check needs one slot. All slots on this machine are in use."
            return f"Your check needs {rec['w']} slots. This machine has {free} free."
        if self.mode == "on" and self._hold(rec, now):
            return "The queue is keeping one slot free briefly after a terminal request."
        return "The queue is taking turns across accounts and making room for wider checks."

    def accounts(self, now):
        """Private views for turn and the waiting messages. The daemon never reads these back."""
        views = {}
        free = max(0, self.slots - self.used(now))
        for kind, jobs in (("running", self.running), ("waiting", self.waiting)):
            for pid, rec in jobs.items():
                row = {"pid": pid}
                if kind == "waiting":
                    row["why"] = self.wait_reason(pid, now, free)
                views.setdefault(rec["uid"], {"running": [], "waiting": []})[kind].append(row)
        return views


# ---------- /proc readers (proc root as an argument, for tests) ----------

def read_argv(pid, proc="/proc"):
    try:
        with open(f"{proc}/{pid}/cmdline", "rb") as f:
            raw = f.read(8192)
    except OSError:
        return None
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a] or None


def read_env(pid, keys=("TREEHOUSE_CHECKQ", "TREEHOUSE_CHECKQ_TEST", "TREEHOUSE_FREES", "TREEHOUSE_PRIORITY"), proc="/proc"):
    try:
        with open(f"{proc}/{pid}/environ", "rb") as f:
            raw = f.read(65536)
    except OSError:
        return {}
    out = {}
    for item in raw.split(b"\0"):
        k, _, v = item.partition(b"=")
        k = k.decode("utf-8", "replace")
        if k in keys:
            out[k] = v.decode("utf-8", "replace")
    return out


def read_status(pid, proc="/proc"):
    """{"uid", "ppid", "pending" (signal mask, int), "state"} or None."""
    try:
        with open(f"{proc}/{pid}/status") as f:
            text = f.read()
    except OSError:
        return None
    out = {"pending": 0}
    for ln in text.splitlines():
        k, _, v = ln.partition(":")
        v = v.strip()
        if k == "Uid":
            out["uid"] = int(v.split()[0])
        elif k == "PPid":
            out["ppid"] = int(v)
        elif k in ("SigPnd", "ShdPnd"):
            out["pending"] |= int(v, 16)
        elif k == "State":
            out["state"] = v[:1]
    return out if "uid" in out else None


STOP_SIGNALS = (1, 2, 3, 9, 15)   # HUP INT QUIT KILL TERM: someone wants it gone, so let it run and go


def wants_to_die(pending):
    return any(pending & (1 << (s - 1)) for s in STOP_SIGNALS)


def in_container(pid, proc="/proc"):
    try:
        with open(f"{proc}/{pid}/cgroup") as f:
            cg = f.read()
    except OSError:
        return False
    return "docker-" in cg or "libpod-" in cg


def session(pid, uid, proc="/proc"):
    """Start in boot ticks and foreground process group in a system login session. A service PTY alone is insufficient."""
    try:
        with open(f"{proc}/{pid}/stat", "rb") as f:
            fields = f.read().rsplit(b")", 1)[1].split()
        born = int(fields[19])
        if int(fields[4]) == 0 or int(fields[2]) != int(fields[5]):
            return born, False
    except (OSError, ValueError, IndexError):
        return None, False
    try:
        with open(f"{proc}/{pid}/cgroup") as f:
            return born, bool(re.search(rf"^0::/user\.slice/user-{uid}\.slice/session-\d+\.scope$", f.read(), re.M))
    except OSError:
        return born, False


def cores_used(path):
    """CPU seconds a cgroup has used so far, or None when it's gone."""
    try:
        with open(os.path.join(path, "cpu.stat")) as f:
            return next(int(ln.split()[1]) for ln in f if ln.startswith("usage_usec")) / 1e6
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def pid_cpu(pid, proc="/proc", tick=100):
    """CPU seconds a process has used so far (all its threads), or None."""
    try:
        with open(f"{proc}/{pid}/stat") as f:
            v = f.read().rsplit(")", 1)[1].split()
        return (int(v[11]) + int(v[12])) / tick
    except (OSError, IndexError, ValueError):
        return None


def job_cgroups(root="/sys/fs/cgroup"):
    """The cgroups of jobs that can't be paused: Nix's builds, and job containers of the system's and each account's
    own Docker (bin/sharedbox-docker puts them in heavy.slice)."""
    import glob
    return [os.path.join(root, "system.slice", "nix-daemon.service"),
            *glob.glob(f"{root}/heavy.slice/docker-*.scope"),
            *glob.glob(f"{root}/user.slice/user-*.slice/user@*.service/heavy.slice/docker-*.scope")]


class Meter:
    """Cores used between two looks, over a changing set of things that each count CPU seconds."""

    def __init__(self):
        self.last = {}   # key -> (seconds used, when)

    def cores(self, now, used):
        """used: {key: CPU seconds so far or None}. A key seen for the first time counts from the next look."""
        out = 0.0
        for k, v in used.items():
            if v is not None and k in self.last and now > self.last[k][1]:
                out += max(0.0, v - self.last[k][0]) / (now - self.last[k][1])
        self.last = {k: (v, now) for k, v in used.items() if v is not None}
        return out


STATE = "/run/sharedbox/checkq.json"  # private recovery record, same location for upgrades and rollback


def queue_full(snap, now_ts, max_age=60):
    """From the daemon's state file: every slot held, or someone already waiting. A stale or missing file (the
    queue isn't running) is never full."""
    if not isinstance(snap, dict) or not 0 <= now_ts - (snap.get("ts") or 0) <= max_age or not snap.get("slots"):
        return False
    return bool(snap.get("waiting")) or (snap.get("holding") or 0) >= snap["slots"]


def checks_summary(snap, now_ts=None):
    """The queue's numbers for other machines (/api/box): {"slots", "holding", "waiting"}, or None when it isn't
    running. No accounts or commands."""
    import time
    now_ts = time.time() if now_ts is None else now_ts
    if not isinstance(snap, dict) or not 0 <= now_ts - (snap.get("ts") or 0) <= 60 or not snap.get("slots"):
        return None
    waiting = snap.get("waiting") or 0
    return {"slots": int(snap["slots"]), "holding": int(snap.get("holding") or 0),
            "waiting": len(waiting) if isinstance(waiting, list) else int(waiting)}


def peer_room(data):
    """fetch_box gets no checks field when the remote queue has stopped updating."""
    checks = (data or {}).get("checks")
    if not isinstance(checks, dict) or data.get("maintenance") or checks.get("waiting") != 0:
        return 0
    slots, held = checks.get("slots"), checks.get("holding")
    if type(slots) is not int or type(held) is not int or not 0 <= held < slots:
        return 0
    return slots - held


def overflow_peer(argv, rows, me, times, wait):
    """The usual machine survey, restricted to peers that fit and beat even the local wait alone."""
    import sbmulti
    options = []
    for row in rows:
        if row["name"] == me:
            options.append(row)
            continue
        data = row.get("data")
        room = peer_room(data)
        if not row["ok"] or not room or not 0 < times.get(row["name"], 0) < wait:
            continue
        w = weight(argv, classify(argv) or "check", data["ncpu"], data["checks"]["slots"])
        if w <= room:
            options.append(row)
    name = sbmulti.pick(options, me)
    return name if name != me else ""


def overflow(argv, snap, now):
    """Only the automatic fallback for pure checks. The explicit --anywhere path stays in box run."""
    if not snap or snap.get("mode") != "on":
        return "--anywhere" if queue_full(snap, now) or overloaded() else ""
    if not checks_summary(snap, now) or kind(argv) != "pure" or os.environ.get("TREEHOUSE_ROUTE") == "local":
        return ""
    w = weight(argv, classify(argv) or "check", os.cpu_count(), snap["slots"])
    if not queue_full(snap, now) and snap["holding"] + w <= snap["slots"]:
        return ""
    wait = snap.get("next_s", 0) - (now - snap["ts"])
    if wait <= 0:
        return ""
    import time
    import sbcommon as sb
    import sbroute
    home = os.path.expanduser("~")
    job = sbroute.Job(argv, os.getcwd(), dict(os.environ), home)
    if job.kind != "pure" or job.stay():
        return ""
    mem = sbroute.Memory(home)
    rec = mem.command(job.key)
    if not rec.get("machines"):
        return ""
    around = sbroute.surroundings(job.root, job.sub, job.kind)
    times = {name: m["s"] for name, m in rec["machines"].items() if sbroute.usable(rec, name, around, now)}
    if not times:
        return ""
    rows, me = sbroute.rooms(sb.load_config(), job, mem)
    return overflow_peer(argv, rows, me, times, wait - (time.time() - now))


def read_state(path=None):
    import json
    if path is None:
        public = read_state(STATE + ".summary")
        if public is not None:
            return public
        path = STATE  # during upgrade from a queue with a single state file
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def my_state():
    snap = read_state() or {}
    if not isinstance(snap.get("running"), int):
        return snap  # older daemon
    mine = read_state(f"{STATE}.users/{os.getuid()}") or {}
    if mine.get("generation") != snap.get("generation"):
        mine = {}
    return {**snap, "running": mine.get("running", []), "waiting": mine.get("waiting", [])}


def summary(snap, now):
    counts = checks_summary(snap, now)
    if not counts:
        return "The check queue is off or has no recent report."
    lines = [f"This machine is using {counts['holding']} of {counts['slots']} slots. "
             f"The queue has {counts['waiting']} waiting."]
    if snap.get("mode") == "report":
        c = snap["comparison"]
        lines.append(f"The new rules would change {c['different']} of {c['decisions']} decisions since the queue started.")
        for key, label in (("weight", "Slot use"), ("foreground", "Terminal requests"), ("age", "Older checks"),
                           ("plan", "Work waiting on a check"), ("headroom", "Keeping a slot free briefly")):
            if c.get(key):
                lines.append(f"{label} would change {c[key]} decisions.")
    elif snap.get("mode") == "on":
        lines.append("The queue takes turns by slots in use.")
    else:
        lines.append("The queue takes turns by number of checks running.")
    return "\n".join(lines)


FRESH_S = 1.5         # a check this young has done nothing yet that a pause could break


def before_turn(pid, argv, proc="/proc"):
    """A heavy job's own program (lib/sharedbox-heavy-run) that hasn't started the job yet: it only waits for its turn."""
    if len(argv) < 3 or argv[1] != "-I" or os.path.basename(argv[2]) != "sharedbox-heavy-run":
        return False
    try:
        with open(f"{proc}/{pid}/task/{pid}/children") as f:
            return not f.read().strip()
    except OSError:
        return False


TURN_STALE = 30       # the queue writes its state at least every 5 s; one this old has no queue behind it


def wait_turn(pid, read=my_state, status=read_status, pause=None, clock=None):
    """Return once the queue has let `pid` (this process) run. The queue pauses a check a moment after it started, and on a
    busy machine later than that: what the check has started by then would run on. "run": it may. "none": no queue here.
    "unlisted": the queue wrote its state three times since and doesn't know this process: it was started after it."""
    import time
    pause, clock = pause or time.sleep, clock or time.time
    family, looks, seen, born = None, 0, set(), int(clock())
    while True:
        snap = read() or {}
        if not snap.get("slots") or clock() - (snap.get("ts") or 0) > TURN_STALE:
            return "none"
        running, waiting = ({r.get("pid") for r in snap.get(k) or [] if isinstance(r, dict)} for k in ("running", "waiting"))
        if pid in running:
            return "run"
        if family is None:      # part of a check that already runs: the queue never lists it by itself
            family, p = set(), pid
            while len(family) < 32 and (p := (status(p) or {}).get("ppid", 0)) > 1:
                family.add(p)
        if family & running:
            return "run"
        if pid in waiting:
            seen.clear()        # in line, also when something else continued it
        elif snap["ts"] > born:
            seen.add(snap["ts"])
            if len(seen) > 2:
                return "unlisted"
        looks += 1
        pause(0.01 if looks < 100 else 0.2)


def main(argv):
    """`sbcheckq.py kind CMD...` prints pure|test|none; `sbcheckq.py full` exits 0 when this machine's queue is
    full or the machine is overloaded (for bin/sharedbox-heavy)."""
    import time
    if argv in (["summary"], ["summary", "--json"]):
        import json
        snap, now = read_state(), time.time()
        report = {}
        if checks_summary(snap, now):
            report = {**checks_summary(snap, now), "mode": snap.get("mode", "off"),
                      "comparison": snap.get("comparison", {}),
                      "mine": [r for r in my_state().get("waiting") or [] if r.get("why")]}
        if "--json" in argv:
            print(json.dumps(report))
        else:
            print(summary(snap, now))
            for row in report.get("mine", []):
                print(f"Your check {row['pid']} is waiting. {row['why']}")
        return 0
    if argv[:1] == ["kind"]:
        print(script_kind(argv[1:]) or "none")
        return 0
    if argv[:1] == ["overflow"]:
        try:
            print(overflow(argv[1:], read_state(), time.time()))
        except Exception:  # An unavailable comparison or survey must leave the command here.
            return 1
        return 0
    if argv[:1] == ["full"]:
        return 0 if queue_full(read_state(), time.time()) or overloaded() else 1
    print(main.__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
