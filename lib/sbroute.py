"""Checks run on the machine with room, by themselves (docs/multibox.md, "Checks that move by themselves").

An agent types `pnpm typecheck` or `python3 -m unittest` as always. A shim (bin/sharedbox-route-shim, first on agents'
PATH) hands type checks, lints and test runs to this module, which runs them on another machine when that is known to
give the same answer sooner. Output, exit code and changed files come back as if the command had run here.

A wrong answer is far worse than a slow one, so nothing moves on a guess:
- Learn first. The first run of a command in a project stays here. Afterwards, in the background, the same files run
  twice on another machine and exit code, test counts and output are compared (compare). Only a command whose
  comparison is clean moves, only to the machine it was compared on, only when it was faster there with the copying
  included, and it is compared again every RECHECK_DAYS.
- Same surroundings. The far side runs the command at the same path, under the same account and machine name, with the
  same tool versions, in a private /tmp, home and network: a database or server of that machine can't be reached, so a
  test that needs one here fails the comparison instead of passing by accident (sandbox_argv).
- Confirm surprises. A command that fails there, or skips tests this exact command wasn't seen to skip, runs again
  here before anyone sees a result, until failures have proved to agree too (believe).
- Lost is not failed. The far side reports the exit code itself; without that report (machine gone, link cut, killed
  for memory) the command runs here. ssh's, the sandbox's or the network helper's exit code is never used.
- Never overwrite newer work. A file changed here while the command ran is kept; the other version is written next to
  it (merge_back).
- Secrets stay. .env files, keys and credentials aren't copied, and only listed environment variables are (ENV_PASS).

Stdlib only.
"""

import array
import collections
import contextlib
import ctypes
import fcntl
import fnmatch
import hashlib
import json
import os
import pwd
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import termios
import time

import sbagents
import sbcheckq
import sbcommon as sb
import sbmulti
import sbsandbox

PROTO = 1
KINDS = ("pure", "test", "browser")      # browser: not a command, only what a test starts (sbbrowser.py)
MIN_S = 6.0            # shorter commands aren't worth moving
FASTER = 0.9           # the other machine must have needed at most this share of the time here
OUT_MAX = 4 << 20      # bytes of output kept to compare; a command that prints more isn't compared
HOLD_S = 60            # output is held this long, so a run that gets lost can start again here without a trace
RECHECK_DAYS = 7
BAD_DAYS = 7           # a command that gave another answer there isn't tried again for this long
LOST_S = 3600          # one that got no answer there (busy, away, not set up) is tried again after this
FAILS_AGREE = 2        # failing runs that matched before a failure there is believed without running it here
COPY_MAX = 6 << 30     # a project bigger than this with its dependencies isn't copied
COPY_MIN = 8.0         # seconds copying may take at least before the command runs here instead
DISK_FREE = 0.15       # no new copy on a machine with less of its disk free
SLOTS = 3              # copies of one project kept per machine, so several checks of it can run there at once
ROOM = 3.0             # free (speed-weighted) cores that let a machine finish as soon as it did in the comparison
SENT_LAG_S = 45        # work just sent somewhere isn't in that machine's load yet
SLOW, TOO_BIG = "took too long", "the project is too big to copy"
BUSY = "its copies of this project are busy"
SERVE = os.environ.get("TREEHOUSE_ROUTE_SERVE") or "/usr/lib/sharedbox/sharedbox-route"   # (the variable: tests)

LOAD = os.getloadavg()[0]     # before the command starts: a big one fills the machine by itself

# environment that travels; anything else the project mentions by name keeps the command here (odd_env)
ENV_PASS = ("LANG", "LC_*", "TZ", "TERM", "CI", "NODE_ENV", "NODE_OPTIONS", "RUST_*", "RUSTFLAGS", "CARGO_TERM_*",
            "CARGO_INCREMENTAL", "GOFLAGS", "GOMAXPROCS", "PYTHON*", "PYTEST_*", "VITEST*", "JEST_*", "DEBUG",
            "FORCE_COLOR", "NO_COLOR", "COLUMNS", "CLAUDECODE", "AI_AGENT", "CODEX_SANDBOX", "OPENCODE", "GEMINI_CLI")
# set by the machine or the agent's program, not by the person running the command
ENV_OWN = ("CLAUDE*", "T3CODE*", "XDG_*", "SSH_*", "DBUS_*", "GTK_*", "GIO_*", "NIX_*", "__*", "SYSTEMD_*", "MEMORY_PRESSURE*",
           "XCURSOR*", "QT*", "VITEST_M*", "TREEHOUSE_*", "SHAREDBOX_*", "HEAVY_*", "npm_*", "OPENCODE_*", "CODEX_*",
           "PATH", "HOME", "USER", "LOGNAME", "SHELL", "SHLVL", "PWD", "OLDPWD", "_", "INVOCATION_ID", "JOURNAL_STREAM",
           "MANAGERPID*", "LD_LIBRARY_PATH", "LIBEXEC_PATH", "INFOPATH", "MANPATH", "LOCALE_ARCHIVE", "TERMINFO*",
           "TZDIR", "NODE_PATH", "NODE_COMPILE_CACHE", "COREPACK_*", "DISABLE_AUTOUPDATER", "GIT_EDITOR", "EDITOR",
           "VISUAL", "PAGER", "GIT_PAGER", "LS_COLORS", "NO_AT_BRIDGE", "NoDefaultCurrentDirectoryInExePath", "HOSTNAME",
           "DOCKER_HOST", "DISPLAY", "WAYLAND_DISPLAY", "COLORTERM", "NVM_*", "ANDROID_*", "TMUX*", "MAIL", "HIST*", "LESS*")
# the far side's own surroundings that its tools need
ENV_FAR = ("PATH", "LANG", "LC_*", "TZDIR", "LOCALE_ARCHIVE", "NIX_LD*", "LD_LIBRARY_PATH", "SHELL", "TERMINFO_DIRS",
           "SSL_CERT_*", "NIX_SSL_CERT_FILE", "NIX_PATH", "VITEST_M*")

DEPS = ("node_modules", ".venv", "venv")
CACHES = ("node_modules/.cache", "node_modules/.vite", "node_modules/.vitest", "node_modules/.vite-temp", "__pycache__",
          ".pytest_cache", ".mypy_cache", ".ruff_cache", ".turbo", ".git", "/target", "/result", "/result-*")
# of the files Git ignores only dependencies (DEPS) and generated code go along: anything else there can be private
# (database dumps, notes) or huge (data, other worktrees)
GENERATED = ("dist", "build", "generated", "__generated__", ".generated", "gen", "*.d.ts", "*.tsbuildinfo", ".next", "*.egg-info")
SECRETS = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*", "id_ed25519*",
           "id_ecdsa*", ".npmrc", ".netrc", ".pypirc", ".envrc", "credentials*", "*credentials.json",
           "service-account*.json", ".aws", ".ssh", ".gnupg", ".docker", ".kube")
# what decides how a check behaves: dependencies as declared and as installed, scripts, and the tools' settings
SETTINGS = ("package.json", "package-lock.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "yarn.lock", "bun.lock", "bun.lockb",
            "tsconfig*.json", "jsconfig.json", "eslint.config.*", ".eslintrc*", ".eslintignore", "vite.config.*", "vitest*.config.*",
            "vitest.workspace.*", "jest.config.*", "babel.config.*", ".babelrc*", ".mocharc*", "biome.json*", ".oxlintrc.json",
            "next.config.*", "pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini", "conftest.py", "ruff.toml", ".ruff.toml", "uv.lock",
            "poetry.lock", "requirements*.txt", ".python-version", "Cargo.toml", "Cargo.lock", "rust-toolchain*", "clippy.toml",
            ".clippy.toml", "go.mod", "go.sum", "go.work", ".gitignore")
INSTALLED = ("node_modules/.pnpm/lock.yaml", "node_modules/.package-lock.json", "node_modules/.yarn-state.yml", ".venv/pyvenv.cfg")
# ignored files a check could read: their contents count too, except in folders that tools fill with state and reports
READABLE = re.compile(r"\.([cm]?[jt]sx?|json|ya?ml|toml|ini|cfg|py|rs|go|css|html|graphql|sql|csv)$")
REPORTS = (".*", "coverage", "*report*", "test-results", "logs", "log", "tmp", "temp", "out", "cache", "*cache*", "*.log")
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".turbo",
             ".git", ".next", "target"}


def match(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


# ---------- what may move ----------

FIXES = {"--fix", "--write", "--fix-dangerously", "--unsafe-fixes", "-u", "--update", "--updateSnapshot",
         "--snapshot-update", "--build", "-b", "--allow-dirty"}


def kind_of(argv, cwd=".", depth=0):
    """"pure" (a type check or lint), "test", or None: everything else stays here. A package.json script counts only
    when every command in it is a known check."""
    if not argv or any(a.split("=")[0] in FIXES for a in argv[1:]):
        return None
    exe, args = os.path.basename(argv[0]), argv[1:]
    if exe in ("npm", "pnpm", "yarn", "bun") and args[:1] not in (["exec"], ["dlx"], ["x"]):
        if exe == "bun" and args[:1] == ["test"]:
            return sbcheckq.kind(argv)
        run = args[:1] == ["run"]
        rest = args[1:] if run else args
        name = rest[0] if rest else ""
        if name == "t" and exe == "npm":
            name = "test"
        if not name or name.startswith("-") or (exe in ("npm", "bun") and not run and name != "test"):
            return None
        extra = [a for a in rest[1:] if a != "--"]
        if any(a.startswith(("--watch", "--ui", "-w", "--workspace", "--filter", "-r")) for a in extra):
            return None
        k = script_kind(cwd, name, depth)
        if k is None and exe == "pnpm" and not run and name in BINS and name not in scripts_of(cwd):
            return kind_of(["npx", *rest], cwd, depth)     # `pnpm vitest run x`: a program, not a script
        return k
    if exe == "uv":
        rest = args[1:] if args[:1] == ["run"] else []
        while rest and rest[0] in ("--frozen", "--locked", "--no-sync", "-q", "--quiet"):
            rest = rest[1:]
        k = kind_of(rest, cwd, depth) if rest and not rest[0].startswith("-") else None
        return k if k == "test" and os.path.isdir(os.path.join(cwd, ".venv")) else None
    if exe == "node" and "--test" in args and not any(a.startswith("--watch") for a in args):
        return "test"
    if exe in ("biome", "oxlint", "ruff", "ty"):
        return "pure" if exe == "oxlint" or args[:1] in (["lint"], ["check"], ["ci"]) else None
    if exe in ("npx", "bunx") or args[:1] == ["exec"]:
        rest = [x for i, x in enumerate(args) if i or x != "exec"]
        while rest and rest[0] in ("-y", "--yes", "--no-install", "--"):
            rest = rest[1:]
        argv = ["node", f"/node_modules/.bin/{os.path.basename(rest[0])}", *rest[1:]] if rest else argv
    label = sbcheckq.classify(argv)
    if label in ("tsc", "tsgo"):
        return "pure"
    if label == "playwright":      # needs the app's server and its browsers, which only exist here
        return None
    return sbcheckq.kind(argv)


BINS = ("vitest", "jest", "mocha", "eslint", "tsc", "tsgo", "biome", "oxlint")
LINTS = re.compile(r"^(lint|typecheck|type-check|check-types|types)(:|$)")


def scripts_of(cwd):
    try:
        with open(os.path.join(cwd, "package.json")) as f:
            scripts = json.load(f).get("scripts")
    except (OSError, ValueError, AttributeError):
        return {}
    return scripts if isinstance(scripts, dict) else {}


def script_kind(cwd, name, depth=0):
    """The kind of a package.json script, from what it runs."""
    scripts = scripts_of(cwd)
    if depth > 4 or not isinstance(scripts.get(name), str):
        return None
    kinds = set()
    for text in [scripts[n] for n in ("pre" + name, name, "post" + name) if isinstance(scripts.get(n), str)]:
        if re.search(r"[;|<>$`()\n]|(?<!&)&(?!&)", text):
            return None
        for part in text.split("&&"):
            try:
                words = shlex.split(part)
            except ValueError:
                return None
            while words and re.match(r"^(CI|NODE_ENV|NODE_OPTIONS|FORCE_COLOR|TZ)=", words[0]):
                words = words[1:]
            if not words or "=" in words[0]:
                return None
            tool = os.path.basename(words[0])
            if tool == "node" and len(words) == 2 and LINTS.match(name) and \
                    re.match(r"^(\./)?[\w./-]*\b(check|lint)[\w-]*\.[cm]?js$", words[1]) and ".." not in words[1]:
                kinds.add("pure")      # the project's own lint: `node scripts/check-imports.mjs`
            elif tool in ("npm", "pnpm", "yarn", "bun", "npx", "bunx", "node", "cargo", "go", "python3", "python", "uv"):
                kinds.add(kind_of(words, cwd, depth + 1))
            elif tool in ("biome", "oxlint", "ruff", "ty"):
                kinds.add(kind_of(words, cwd, depth + 1))
            else:   # node_modules/.bin/TOOL
                kinds.add(kind_of(["npx", *words], cwd, depth + 1))
    if not kinds or None in kinds:
        return None
    return "test" if "test" in kinds else "pure"


def outside(argv, cwd, root):
    """An argument that names something outside the project: the far side wouldn't have it."""
    for a in argv[1:]:
        for p in {a, a.partition("=")[2]}:
            if p.startswith(("/", "~")) or ".." in p.split("/"):
                full = os.path.realpath(os.path.join(cwd, os.path.expanduser(p)))
                if full != root and not full.startswith(root + "/"):
                    return p
    return ""


def git(root, *args, **kw):
    r = subprocess.run(["git", "-C", root, *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                       env=dict(os.environ, LC_ALL="C"), **kw)       # C: git grep is several times faster in it
    return r.stdout if r.returncode in (0, 1) else b""


def agent_env(pid=None, proc="/proc"):
    """The environment of the agent's program that started this command, {} when none did. What a command has from there
    (a sign-in, T3's own PORT) was set for the agent, not for the project."""
    pid = os.getppid() if pid is None else pid
    for _ in range(40):
        p = sbagents.read_proc(pid, proc) if pid > 1 else None
        if not p:
            return {}
        if sbagents.which(*p):
            try:
                with open(f"{proc}/{pid}/environ", "rb") as f:
                    return dict(x.split("=", 1) for x in f.read().decode(errors="replace").split("\0") if "=" in x)
            except OSError:
                return {}
        try:
            with open(f"{proc}/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return {}
    return {}


def odd_env(root, env, given=None):
    """Environment variables that don't travel and that the project names. given: the agent's own (agent_env); one with
    the same value there isn't the project's. It doesn't travel either: a test that does need it fails the comparison
    (Learn first) and stays here."""
    given = given or {}
    names = [n for n in env if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) and not match(n, ENV_PASS + ENV_OWN)
             and given.get(n) != env[n]]
    if not names:
        return []
    found = git(root, "grep", "-hoIwF", "--untracked", *[x for n in names for x in ("-e", n)])
    return sorted(set(found.decode(errors="replace").split()) & set(names))


def listening(procnet="/proc/net"):
    out = set()
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(procnet, name)) as f:
                for ln in f.read().splitlines()[1:]:
                    c = ln.split()
                    if c[3] == "0A":
                        out.add(int(c[1].rsplit(":", 1)[1], 16))
        except (OSError, IndexError, ValueError):
            pass
    return out


def content(path, most=1 << 20):
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= most:
            with open(path, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        return str(os.path.getsize(path))
    except OSError:
        return "?"


def left_out_contents(root, left):
    """Contents of the files that aren't copied and that a check could read, one entry each (200 per folder)."""
    out = []
    for n in left:
        if any(match(p, REPORTS) for p in n.rstrip("/").split("/")):
            continue
        files, todo = [], [n.rstrip("/")]
        while todo and len(files) <= 200:
            p = todo.pop()
            full = os.path.join(root, p)
            if os.path.isdir(full) and not os.path.islink(full):
                with contextlib.suppress(OSError):
                    todo += [f"{p}/{e}" for e in sorted(os.listdir(full)) if e not in SKIP_DIRS and not match(e, REPORTS)]
            elif READABLE.search(p):
                files.append(p)
        out += [f"{p} {content(os.path.join(root, p))}" for p in files[:200]]
    return out


def surroundings(root, sub, kind="test", ports=None):
    """What a comparison depended on besides the project's own files, one entry each. Settings: dependencies, scripts and
    the tools' configuration (SETTINGS, INSTALLED). And what is here but not on the far side: .env files, other files Git
    ignores by name (numbers in it don't count) and, where a check could read them, by content, and for tests the servers
    here that the project names by port. A clean comparison holds for every worktree that has no others (known)."""
    hidden = left_out(root)
    seen, envs = [re.sub(r"\d+", "#", n) for n in hidden if not match(os.path.basename(n.rstrip("/")), SECRETS)], []
    seen += left_out_contents(root, hidden)
    for d in sorted({root, os.path.normpath(os.path.join(root, sub))}):
        seen += [f"{n} {content(os.path.join(d, n), 32 << 20)}" for n in INSTALLED if os.path.exists(os.path.join(d, n))]
        with contextlib.suppress(OSError):
            for e in sorted(os.scandir(d), key=lambda e: e.name):
                if match(e.name, SETTINGS):
                    seen.append(f"{os.path.relpath(e.path, root)} {content(e.path, 32 << 20)}")
                if match(e.name, SECRETS):
                    st = e.stat(follow_symlinks=False)
                    seen.append(f"{os.path.relpath(e.path, root)} {content(e.path)}")
                    if stat.S_ISREG(st.st_mode) and ".env" in e.name:
                        envs.append(e.path)
    ports = sorted(listening() if ports is None else ports) if kind == "test" else []
    if ports:
        rx = r"(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(" + "|".join(map(str, ports)) + r")\b"
        hits = git(root, "grep", "-hoIE", "--untracked", rx).decode(errors="replace").split()    # not the ignored files:
        for p in envs:                                                                           # they can be gigabytes
            with contextlib.suppress(OSError), open(p, errors="replace") as f:
                hits += [m.group(0) for m in re.finditer(rx, f.read(1 << 20))]
        seen += sorted({x.rsplit(":", 1)[1] for x in hits})
    out = sorted({hashlib.sha256(x.encode()).hexdigest()[:12] for x in seen})
    return out if len(out) <= 500 else [hashlib.sha256("".join(out).encode()).hexdigest()[:12]]


def known(around, seen):
    """Whether everything in around was there when a comparison was clean."""
    return isinstance(seen, list) and set(around) <= set(seen)


def fingerprint(root):
    """What the project's files are now: HEAD plus every changed or untracked file's size and time."""
    h = hashlib.sha256(git(root, "rev-parse", "HEAD"))
    for row in git(root, "status", "--porcelain=v1", "-z", "-uall").split(b"\0"):
        if not row:
            continue
        h.update(row + b"\0")
        with contextlib.suppress(OSError, ValueError):
            st = os.lstat(os.path.join(root.encode(), row[3:]))
            h.update(f"{st.st_size} {st.st_mtime_ns}".encode())
    return h.hexdigest()


def stdin_has_data():
    try:
        st = os.fstat(0)
        if stat.S_ISREG(st.st_mode):
            return st.st_size > 0
        if stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
            n = array.array("i", [0])
            fcntl.ioctl(0, termios.FIONREAD, n)
            return n[0] > 0
        return stat.S_ISCHR(st.st_mode) and os.isatty(0)
    except OSError:
        return False


# ---------- comparing two runs ----------

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
TIMES = [(re.compile(r"\b\d+(\.\d+)?\s?(ms|µs|us|ns|s|sec|secs|seconds?|m|min|minutes?)\b"), "<t>"),
         (re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?(\.\d+)?\s?([AP]M)?\b"), "<t>"),
         (re.compile(r"\b\d{4}-\d\d-\d\d[T ]?"), "<d>"),
         (re.compile(r"\b0x[0-9a-f]+\b"), "<hex>"),
         (re.compile(r"/tmp/[^\s'\":,)]+"), "<tmp>"),
         (re.compile(r"\(<t>\)|\bin <t>|<t>(?=\s|$)"), "")]
# vitest names a file that passed only when it was slow; which ones are says nothing, the totals say how many passed
PASSED_FILE = re.compile(r"^[✓√] \S+ \(\d+ tests?\)$")
TOTALS = re.compile(r"^Tests \d+ passed \(\d+\)$")
OURS = re.compile(r"\[treehouse\] [^\n]*\n?")     # the check queue's notices: only on a machine that is busy
COUNTS = re.compile(r"\b\d+ (passed|failed|skipped|todo|pending|ignored|filtered|xfailed|xpassed|errors?|warnings?|tests?|"
                    r"problems?|files?)\b|^(Ran \d+|OK\b|FAILED|ok\s|FAIL\b|PASS\b|--- (FAIL|SKIP)|FAIL:|ERROR:|"
                    r"(#|ℹ) (tests|pass|fail|skipped|todo|cancelled) )", re.I)
MISSING = re.compile(r"cannot find|can't (find|resolve)|could not (find|resolve)|failed to (resolve|load)|unable to resolve|"
                     r"no such file|does not exist|not found|ENOENT|ModuleNotFound|ImportError|unresolved import", re.I)
SKIPPED = re.compile(r"\b(\d+) (?:skipped|todo|pending|ignored)\b|\bskipped=(\d+)|(?:#|ℹ) (?:skipped|todo) (\d+)", re.I)


def lines_of(text):
    """The output's lines without colours, times and temporary names, in a fixed order (parallel tests print in any)."""
    text = OURS.sub("", ANSI.sub("", text)).replace("\r", "\n")
    for rx, to in TIMES:
        text = rx.sub(to, text)
    return sorted(filter(None, (re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n"))))


def skips(text):
    return sum(int(next(filter(None, m))) for m in SKIPPED.findall(ANSI.sub("", text)) if any(m))


CUT = "[treehouse: more output before this]\n"


class Tail:
    """The last OUT_MAX bytes of an output. One that was longer starts with CUT, which compare never calls the same."""

    def __init__(self):
        self.parts, self.size, self.cut = collections.deque(), 0, False

    def add(self, b):
        self.parts.append(b)
        self.size += len(b)
        while self.size - len(self.parts[0]) >= OUT_MAX:
            self.size -= len(self.parts.popleft())
            self.cut = True

    def text(self):
        return (CUT if self.cut else "") + b"".join(self.parts).decode(errors="replace")


def missing(text):
    """The lines that say something isn't there, as short hashes: a file the copy left out would show up as one."""
    return sorted({hashlib.sha256(x.encode()).hexdigest()[:12] for x in lines_of(text) if MISSING.search(x)})


def compare(kind, here, there):
    """"" when two runs gave the same answer, else what differs. here, there: (exit code, output)."""
    if CUT in (here[1][:len(CUT)], there[1][:len(CUT)]):
        return "it prints too much to compare"
    if here[0] != there[0]:
        return f"exit code {here[0]} here, {there[0]} there"
    a, b = lines_of(here[1]), lines_of(there[1])
    if a == b:
        return ""
    if kind == "test":
        ca, cb = [x for x in a if COUNTS.search(x)], [x for x in b if COUNTS.search(x)]
        if any(map(TOTALS.match, ca)) and any(map(TOTALS.match, cb)):      # every test passed on both sides
            ca, cb = [[x for x in c if not PASSED_FILE.match(x)] for c in (ca, cb)]
        if ca and ca == cb:
            return ""
        a, b = (ca, cb) if ca or cb else (a, b)
    odd = next((f"only here: {x[:120]}" for x in a if x not in b), "") or \
        next((f"only there: {x[:120]}" for x in b if x not in a), "the order or number of lines differs")
    return f"different output ({odd})"


# ---------- what has been learned (~/.sharedbox/route/state.json) ----------

def normal(argv):
    """The command with file names and test-name filters blanked: what one comparison vouches for."""
    out, name_next = [], False
    for i, a in enumerate(argv):
        if name_next:
            a, name_next = "<name>", False
        elif a in ("-t", "-k", "--testNamePattern", "--test-name-pattern", "-run"):
            name_next = True
        elif i and not a.startswith("-") and ("/" in a or re.search(r"\.\w{1,4}(:\d+)?$", a)):
            a = "<path>"
        if not (a == "<path>" and out and out[-1] == a):
            out.append(a)
    return out


class Memory:
    def __init__(self, home):
        self.dir = os.path.join(home, ".sharedbox", "route")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, "state.json")

    def read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def update(self, fn):
        with sb.file_lock(self.path + ".lock", wait=10):
            d = self.read()
            out = fn(d)
            fams = d.get("commands") or {}
            for k in sorted(fams, key=lambda k: fams[k].get("at", 0))[:-400]:
                del fams[k]
            tmp = f"{self.path}.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)
            return out

    def command(self, key, fn=None):
        """One command's record; fn(record) changes it."""
        if fn is None:
            return (self.read().get("commands") or {}).get(key) or {}
        return self.update(lambda d: fn(d.setdefault("commands", {}).setdefault(key, {})))

    def stayed(self, job, why):
        """Why this command wasn't compared, or can't move, for `box route`."""
        with contextlib.suppress(Exception):     # bookkeeping: never in the way of the command
            self.command(job.key, lambda r: r.update(cmd=shlex.join(normal(job.argv))[:200], project=job.name, sub=job.sub,
                                                     kind=job.kind, at=time.time(), last=why))

    def pending(self, now=None):
        """{machine: cores} sent from here a moment ago."""
        now, out = now or time.time(), {}
        for s in self.read().get("sent") or []:
            if now - s["t"] < SENT_LAG_S:
                out[s["m"]] = out.get(s["m"], 0) + sbmulti.PENDING_CORES
        return out

    def sent(self, machine):
        def add(d):
            d["sent"] = [s for s in d.get("sent") or [] if time.time() - s["t"] < SENT_LAG_S]
            d["sent"].append({"m": machine, "t": time.time(), "pid": os.getpid()})
        self.update(add)

    def ended(self):
        self.update(lambda d: d.__setitem__("sent", [s for s in d.get("sent") or [] if s.get("pid") != os.getpid()]))


def crowded(text):
    """Whether the run that just ended here waited for its turn or shared the machine with too much else: its time says
    what the command takes here today, not what it takes when there is room."""
    return "waits its turn" in text or LOAD > 0.75 * (os.cpu_count() or 1)


def timed(rec, secs, text):
    """Note how long the command took here."""
    k = "crowded" if crowded(text) else "here"
    rec[k] = [*(rec.get(k) or []), round(secs, 1)][-3:]


def usual(rec):
    """Seconds the command takes here: with room if that was ever seen."""
    return statistics.median(rec.get("here") or rec.get("crowded") or [0])


def usable(rec, machine, around, now):
    """Whether a comparison still vouches for this command on that machine."""
    m = (rec.get("machines") or {}).get(machine) or {}
    return bool(m.get("clean") and known(around, m.get("around")) and now - m.get("at", 0) < RECHECK_DAYS * 86400
                and m.get("s") and m["s"] <= FASTER * usual(rec))


def tried(rec, machine, around, now):
    """Compared there not long ago with a bad or slow result: not worth trying again yet."""
    m = (rec.get("machines") or {}).get(machine) or {}
    if m.get("lost"):
        return now - m["at"] < LOST_S
    no = m.get("no") or {}
    if no and now - no["at"] < BAD_DAYS * 86400 and known(no["around"], around):
        return True       # with nothing more than this here, it already gave another answer
    return bool(m.get("clean") and known(around, m.get("around")) and now - m["at"] < BAD_DAYS * 86400)


def noted(old, new):
    """A machine's record after another comparison. What was shown for one worktree stays when a second one, with things
    around it that the first didn't have, gives another answer; without such things the command itself isn't dependable."""
    old, new = dict(old or {}), dict(new)
    if new.get("clean"):
        seen = old.get("around") if new["at"] - old.get("at", 0) < RECHECK_DAYS * 86400 else None
        if isinstance(seen, list):
            new["around"] = sorted({*seen, *new["around"]})
        if old.get("no") and not known(old["no"]["around"], new["around"]):
            new["no"] = old["no"]
        return new
    if new.get("lost"):
        return dict(old, clean=False, lost=True, at=new["at"], why=new["why"])
    no = {"around": new["around"], "at": new["at"], "why": new["why"]}
    if old.get("clean") and not known(new["around"], old.get("around")):
        return dict(old, no=no)
    new.pop("around")
    return dict(new, no=no)


def believe(kind, rec, exact, rc, text):
    """"" when a far run's result can be handed over as it is, else why it runs here first."""
    if rc >= 126:
        return f"it ended with {rc} there"
    if rc and rec.get("fails_agree", 0) < FAILS_AGREE:
        return "it failed there"
    if rc and not set(missing(text)) <= set(rec.get("missing") or []):
        return "something is missing there"
    n = skips(text) if kind == "test" else 0
    if n and n != (rec.get("skips") or {}).get(exact, 0):
        return "it skipped tests there"
    return ""


# ---------- one command ----------

class Job:
    def __init__(self, argv, cwd, env, home):
        self.argv, self.cwd, self.env, self.home = argv, os.path.realpath(cwd), env, home
        self.kind = kind_of(argv, cwd)
        self.root = ""
        if self.kind:
            root, is_git = sbmulti.project_root(self.cwd)
            self.root = os.path.realpath(root) if is_git else ""
        if self.root:
            self.sub = os.path.relpath(self.cwd, self.root)
            common = git(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
            self.project = os.path.realpath(common or self.root)     # the same for every worktree of a project
            base = os.path.basename(self.project.removesuffix("/.git"))
            self.name = re.sub(r"[^A-Za-z0-9._-]", "_", base)[:40] or "project"
            self.exact = self.digest(*argv)
            self.key = self.digest(*normal(argv))

    def digest(self, *parts):
        return hashlib.sha256("\0".join([self.project, self.sub, *parts]).encode()).hexdigest()[:16]

    def stay(self):
        """Why this command can't move at all, or ""."""
        if not self.kind:
            return "not a check that can move"
        if not self.root:
            return "not in a Git project"
        if self.root == os.path.realpath(self.home):
            return "the home folder is the project"
        if (p := outside(self.argv, self.cwd, self.root)):
            return f"it names a path outside the project ({p})"
        if stdin_has_data():
            return "it reads input"
        if self.kind == "test" and (odd := odd_env(self.root, self.env, agent_env())):    # compilers and linters read none
            return "the project uses environment variables that stay here (" + ", ".join(odd[:4]) + ")"
        return ""

    def links(self):
        """Dependency folders that are links to a folder outside the project (worktrees often share one): these are
        copied too and appear at their own path."""
        out = []
        for d in {self.root, self.cwd}:
            for n in DEPS:
                p = os.path.join(d, n)
                if os.path.islink(p):
                    t = os.path.realpath(p)
                    if os.path.isdir(t) and not t.startswith((self.root + "/", "/nix/", "/usr/")):
                        out.append(t)
        return sorted(set(out))

    def request(self):
        me = pwd.getpwuid(os.getuid())
        tool = os.path.basename(self.argv[0])
        names = {tool, "node"} if tool in ("npm", "npx", "pnpm", "yarn", "bun") else {tool, "python3"}
        return {"v": PROTO, "name": self.name, "project": f"{socket.gethostname()}:{self.project}", "root": self.root,
                "sub": self.sub, "links": self.links(), "home": self.home, "user": me.pw_name, "uid": me.pw_uid,
                "host": socket.gethostname(), "argv": self.argv, "tools": versions(names, self.env.get("PATH", "")),
                "one": same_output(),
                "env": {k: v for k, v in self.env.items() if match(k, ENV_PASS) and not match(k, ("VITEST_M*",))}}


def same_output():
    """Whether stdout and stderr go to the same place (2>&1): then the order between them matters."""
    try:
        a, b = os.fstat(1), os.fstat(2)
        return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    except OSError:
        return False


def versions(names, path):
    """{tool: its real file, plus the compiler version behind a rustup proxy}: equal on both machines, or it stays."""
    dirs = [d for d in path.split(":") if d and "/.claude/" not in d and not d.endswith("/route-bin")]
    out = {"the time zone": os.path.realpath("/etc/localtime").rpartition("zoneinfo/")[2]}
    for n in sorted(names):
        p = shutil.which(n, path=":".join(dirs))
        out[n] = os.path.realpath(p) if p else ""
        if n == "cargo" and p:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                out["rustc"] = subprocess.run(["rustc", "-V"], capture_output=True, text=True, timeout=10,
                                              env=dict(os.environ, PATH=":".join(dirs))).stdout.strip()
    return out


# ---------- the near side of a run elsewhere ----------

class Lost(Exception):
    """No trustworthy result came back; the command runs here."""


def ssh_argv(home, own=""):
    """ssh with one lasting connection per machine; own: apart from the others, so their copying doesn't hold it up."""
    d = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "treehouse-route")
    opts = [*sbmulti.SSH_OPTS, "-o", "ConnectTimeout=4", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
    with contextlib.suppress(OSError):
        os.makedirs(d, mode=0o700, exist_ok=True)
        opts += ["-o", "ControlMaster=auto", "-o", f"ControlPath={d}/%C{own}", "-o", "ControlPersist=60"]
    return ["ssh", *opts]


def ignored(root):
    names = git(root, "ls-files", "-oi", "--exclude-standard", "--directory", "-z").decode("utf-8", "surrogateescape")
    return [n for n in names.split("\0") if n]


def cargo_builds(root):
    """Cargo's build folders below the top one (src-tauri/target): gigabytes. Not copied; the copy there keeps its own."""
    return [n for n in ignored(root) if n.endswith("/target/")]


def left_out(root):
    """The files and folders Git ignores that aren't copied."""
    out = []
    for n in ignored(root):
        base = os.path.basename(n.rstrip("/"))
        if base not in DEPS and base not in SKIP_DIRS and not match(base, GENERATED):
            out.append(n)
    return out


def filters(tracked, hidden=()):
    """rsync's rules: private and big ignored files out, caches out, dependencies in as they are, secrets out unless Git
    has them anyway. H: not sent, and deleted there."""
    out = [f"--filter=H /{glob_quote(n)}" for n in hidden]
    out += [f"--exclude={c}" for c in CACHES]
    out += [f"--include={d}/***" for d in DEPS]
    out += [f"--include=/{glob_quote(t)}" for t in tracked]
    out += [f"--exclude={s}" for s in SECRETS]
    out += ["--include=.next/", "--include=.next/types/***", "--include=.next/dev/", "--include=.next/dev/types/***",
            "--exclude=.next/dev/*", "--exclude=.next/*"]
    return out


def glob_quote(p):
    return re.sub(r"([*?\[\\])", r"\\\1", p)


def tracked_secrets(root):
    names = git(root, "ls-files", "-z").decode("utf-8", "surrogateescape").split("\0")
    return [n for n in names if n and any(match(part, SECRETS) for part in n.split("/"))]


def die_with_parent():
    """In a child, before its program starts: it ends when this process does, so nothing keeps writing to a copy that
    another run may take next."""
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)


class Run:
    """One run on another machine: copy, run, collect. out(stream, bytes) gets the output as it comes."""

    def __init__(self, job, machine, dest, copy_s, out=None, fresh=False, leave=(), src="", rules=()):
        self.job, self.machine, self.dest, self.copy_s = job, machine, dest, copy_s
        self.hidden, self.t0 = left_out(job.root), time.time()
        # leave: files that must be missing there (a comparison: what the run here has just written)
        self.src = src or job.root      # rules: made when src was set aside
        self.rules = list(rules) or [*(f"--exclude=/{glob_quote(n)}" for n in cargo_builds(job.root)),
                      *filters(tracked_secrets(job.root), [*self.hidden, *leave])]
        self.out, self.fresh = out, fresh
        self.err = tempfile.TemporaryFile()
        self.p = None

    def far(self):
        self.err.seek(0)
        lines = self.err.read().decode(errors="replace").strip().splitlines()
        return lines[-1][:200] if lines else "no answer"

    def line(self, timeout):
        """One JSON answer from the far side."""
        buf, end = b"", time.time() + timeout
        while not buf.endswith(b"\n"):
            if not select.select([self.p.stdout], [], [], max(0, end - time.time()))[0]:
                raise Lost(f"{self.machine} didn't answer")
            b = os.read(self.p.stdout.fileno(), 1)
            if not b:
                raise Lost(f"{self.machine}: {self.far()}")
            buf += b
        try:
            d = json.loads(buf)
        except ValueError:
            raise Lost(f"{self.machine}: odd answer") from None
        if not d.get("ok"):
            raise Lost(f"{self.machine}: {d.get('why') or 'it said no'}")
        return d

    def tell(self, d):
        try:
            self.p.stdin.write(json.dumps(d).encode() + b"\n")
            self.p.stdin.flush()
        except OSError:
            raise Lost(f"{self.machine}: {self.far()}") from None

    def exact(self, n):
        buf = b""
        while len(buf) < n:
            # the far side sends something every 2 seconds
            if not select.select([self.p.stdout], [], [], 20)[0]:
                raise Lost(f"{self.machine} stopped answering")
            b = os.read(self.p.stdout.fileno(), n - len(buf))
            if not b:
                raise Lost(f"{self.machine} went away")
            buf += b
        return buf

    def go(self):
        """(exit code, output, changed files). Raises Lost."""
        self.p = subprocess.Popen([*ssh_argv(self.job.home), self.dest, f"exec bash -lc 'exec {SERVE} serve'"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, preexec_fn=die_with_parent)
        self.tell(dict(self.job.request(), fresh=self.fresh))
        d = self.line(12)
        self.base, self.other = d["base"], d.get("other", True)
        self.copy()
        self.tell({"go": True})
        self.line(60)
        text = Tail()
        while True:
            head = self.exact(5)
            kind, body = head[:1], self.exact(int.from_bytes(head[1:], "big"))
            if kind in (b"o", b"e"):
                text.add(body)
                if self.out:
                    self.out(kind, body)
            elif kind == b"x":
                d = json.loads(body)
                if not isinstance(d.get("rc"), int):
                    raise Lost(f"{self.machine}: {d.get('why') or 'it was stopped there'}")
                return d["rc"], text.text(), d["changed"]

    def rsync(self, *args, timeout):
        argv = ["rsync", "-a", "-z", "--zc=lz4", "-e", shlex.join(ssh_argv(self.job.home)), *args]
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               timeout=timeout, preexec_fn=die_with_parent)
        except subprocess.TimeoutExpired:
            raise Lost(f"copying to {self.machine} {SLOW}") from None
        if r.returncode:
            why = r.stderr.decode(errors="replace").strip().splitlines() or [f"rsync {r.returncode}"]
            raise Lost(f"copying: {why[-1][:200]}")

    def size(self):
        """Bytes a full copy of the project takes."""
        r = subprocess.run(["rsync", "-an", "--stats", *self.rules, self.src + "/",
                            "/nonexistent-treehouse/"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
                           env=dict(os.environ, LC_ALL="C"))
        m = re.search(r"^Total file size: ([\d,.]+)", r.stdout, re.M)
        return int(re.sub(r"\D", "", m.group(1))) if m else COPY_MAX + 1

    def copy(self):
        end = time.time() + self.copy_s
        # Times to the nanosecond: by default a file of the same size written in the same second counts as the same. A
        # copy last filled from another worktree is compared by content and loses its caches (Python's go by size and
        # second too).
        same = ["--modify-window=-1", *(["--checksum", "--delete-excluded"] if self.other else ["--delete"])]
        self.rsync(*same, *self.rules, self.src + "/",
                   f"{self.dest}:{self.base}/tree/", timeout=self.copy_s)
        for i, d in enumerate(self.job.links()):
            self.rsync(*same, *filters([]), d + "/", f"{self.dest}:{self.base}/link{i}/",
                       timeout=max(1, end - time.time()))

    def bring_back(self, changed):
        """The files the command changed there, merged into the project. Returns the ones kept back."""
        want = [c["p"] for c in changed if c.get("now")]
        stage = tempfile.mkdtemp(prefix="in-", dir=os.path.join(self.job.home, ".sharedbox", "route"))
        try:
            if want:
                with tempfile.NamedTemporaryFile() as f:
                    f.write(b"\0".join(os.fsencode(p) for p in want))
                    f.flush()
                    self.rsync("--from0", f"--files-from={f.name}", f"{self.dest}:{self.base}/tree/", stage + "/",
                               timeout=600)
            return merge_back(self.job.root, stage, changed, self.hidden, self.t0)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def close(self):
        if self.p:
            with contextlib.suppress(OSError):
                self.p.stdin.close()       # the far side stops the command when this closes
            with contextlib.suppress(OSError):
                self.p.stdout.close()
            try:
                self.p.wait(3)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.err.close()


def inside(root, rel):
    """The path of a file in the project, or "" when it would land outside it (also through a linked folder)."""
    parts = rel.split("/")
    if rel.startswith("/") or not rel or any(x in ("", ".", "..") for x in parts) or parts[0] == ".git":
        return ""
    parent = os.path.dirname(os.path.join(root, rel))
    real = os.path.realpath(parent)
    return os.path.join(root, rel) if real == root or real.startswith(root + "/") else ""


def stamp(path):
    """[size, time] of a file or link here, None when there is none."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def merge_back(root, stage, changed, hidden=(), since=0.0):
    """Put changed files in place, each only when the one here is still the one that was copied over. Returns the names
    of the files kept because they changed here meanwhile (the other version is next to them). hidden: what wasn't copied
    (a coverage report, say): one there is replaced when nothing has written to it since the run began."""
    def intact(path, c):
        now = stamp(path)
        if now and not c.get("was") and any(c["p"] == h or h.endswith("/") and c["p"].startswith(h) for h in hidden):
            return now[1] < since * 1e9
        return now == c.get("was")

    kept = []
    for c in changed:
        path = inside(root, c["p"])
        if not path:
            continue
        new, untouched = os.path.join(stage, c["p"]), intact(path, c)
        if not c.get("now"):
            if untouched and c.get("was"):
                with contextlib.suppress(OSError):
                    os.unlink(path)
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            kept.append(c["p"])
            continue
        if not untouched and same_file(path, new):
            continue
        dst = path if untouched else path + ".treehouse-remote"
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = f"{dst}.treehouse-{os.getpid()}"
        if os.path.islink(new):
            os.symlink(os.readlink(new), tmp)
        else:
            shutil.copy2(new, tmp)
        if untouched and not intact(path, c):    # changed while it was being copied
            dst, untouched = path + ".treehouse-remote", False
        os.replace(tmp, dst)
        if not untouched:
            kept.append(c["p"])
    return kept


def same_file(a, b):
    try:
        if os.path.islink(a) or os.path.islink(b):
            return os.path.islink(a) and os.path.islink(b) and os.readlink(a) == os.readlink(b)
        with open(a, "rb") as x, open(b, "rb") as y:
            return x.read() == y.read()
    except OSError:
        return False


# ---------- deciding ----------

def say(text):
    with contextlib.suppress(OSError):
        os.write(2, f"[treehouse] {text}\n".encode())


def kinds_on(cfg, home):
    """The kinds that move: ROUTE_CHECKS for the machine, `box route off` for one account."""
    d = os.path.join(home, ".sharedbox", "route")
    if os.path.exists(os.path.join(d, "off")):
        return ()
    want = str(os.environ.get("TREEHOUSE_ROUTE_ON") or cfg.get("ROUTE_CHECKS") or "").replace(",", " ").split()
    return tuple(k for k in KINDS if k in want and not (k == "browser" and os.path.exists(os.path.join(d, "browsers-off"))))


SHIMS = "/usr/lib/sharedbox/route-bin"


def session_path(cfg, home, env=os.environ, shims=SHIMS):
    """At the start of a Claude Code session (its hook runs `box status --agent`), for the shell of the session's commands:
    no job control, and the shims first on the PATH. The other agents get the PATH from their launcher (sharedbox-tools).
    Job control: Claude Code copies `set -o monitor` from the interactive shell. A shell with it takes a check the queue
    pauses (SIGSTOP, sharedbox-checkq) for one that ended with 147 and goes on to the next command while it still runs."""
    f = env.get("CLAUDE_ENV_FILE")
    if not f:
        return
    with open(f, "a") as out:
        out.write("set +m\n")
        if kinds_on(cfg, home) and sb.boxes(cfg) and os.path.isdir(shims):
            out.write(f'export PATH="{shims}:$PATH"\n')


# ---------- box route ----------

def cmd_route(cfg, home, a):
    """`box route`: what moves, what was learned; on/off for this account; forget: compare everything again."""
    mem = Memory(home)
    off = os.path.join(mem.dir, "off")
    if a.op == "browsers":
        if a.which == "off":
            with open(os.path.join(mem.dir, "browsers-off"), "w"):
                pass
            print("Browsers of tests start on this machine from now on. Ones that run elsewhere now finish there.")
        elif a.which == "on":
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(mem.dir, "browsers-off"))
            print("Browsers of tests may run on another machine again." if "browser" in kinds_on(cfg, home)
                  else "Moving browsers isn't turned on for this machine.")
        else:
            import sbbrowser
            print("\n".join(sbbrowser.lines(home) or ["No browser has moved yet."]))
        return
    if a.op == "off":
        with open(off, "w"):
            pass
        print("Checks you or your agents start stay on this machine from now on. Turn it back on: box route on")
        return
    if a.op == "on":
        with contextlib.suppress(OSError):
            os.unlink(off)
    if a.op == "forget":
        mem.update(lambda d: d.pop("commands", None))
        print("Forgotten. Each check is compared again before it moves.")
        return
    on, cmds, now = kinds_on(cfg, home), mem.read().get("commands") or {}, time.time()
    if a.json:
        print(json.dumps({"kinds": on, "commands": list(cmds.values())}))
        return
    names = {"pure": "type checks and lints", "test": "tests", "browser": "the browsers of tests"}
    if os.path.exists(off):
        print("Off for you: your checks stay on this machine. Turn it on: box route on")
    elif not on:
        print("Off on this machine: checks stay here.")
    else:
        print(f"On for {' and '.join(names[k] for k in on)}. One moves to another machine once a comparison showed the same "
              "result there, sooner.")
    for c in sorted(cmds.values(), key=lambda c: -c.get("at", 0))[:30]:
        here = usual(c)
        for m, r in sorted((c.get("machines") or {}).items()):
            fine = r.get("clean") and r.get("s") and r["s"] <= FASTER * here and now - r["at"] < RECHECK_DAYS * 86400
            what = (f"moves to {m}: {r['s']:.0f} s there, {here:.0f} s here" + (f", {r['runs']} so far" if r.get("runs") else "")
                    if fine else f"stays: {m} isn't sooner ({r['s']:.0f} s there, {here:.0f} s here)" if r.get("clean") and r.get("s")
                    else f"stays, compared with {m}: {r.get('why') or 'unknown'}" if not r.get("lost")
                    else f"stays for now: no comparison with {m} ({r.get('why')})")
            print(f"  {c.get('project')}: {c.get('cmd')}\n    {what}")
        if c.get("last"):
            print(("" if c.get("machines") else f"  {c.get('project')}: {c.get('cmd')}\n") + f"    last time it stayed: {c['last']}")
    if "browser" in on:
        import sbbrowser
        print("\n".join(["Browsers of tests:", *(sbbrowser.lines(home) or ["  none have moved yet"])]))


def add_parsers(s, cfg, home):
    x = s.add_parser("route", help="checks that run on another machine by themselves: what moves and why (on | off | forget)")
    x.add_argument("op", nargs="?", default="status", choices=["status", "on", "off", "forget", "browsers"])
    x.add_argument("which", nargs="?", choices=["on", "off"], help="browsers on | off: only the browsers of tests")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=lambda a: cmd_route(cfg, home, a))


def rooms(cfg, job, mem):
    """sbmulti.survey's rows with the work sent from here a moment ago counted in."""
    return sbmulti.survey(sb, cfg, pwd.getpwuid(os.getuid()).pw_name, job.home, check_ssh=False, pending=mem.pending())


def choose(rows, good, me):
    """The machine for a command that was compared on the machines in good, where it was faster than here: the roomiest
    of them that is as free as it was then, even when this machine is idle too; else one with clearly more room."""
    rows = [r for r in rows if r["here"] or r["name"] in good]
    free = [r for r in rows if not r["here"] and r["ok"] and r["score"] >= ROOM]
    return min(free, key=lambda r: (-r["score"], r["name"]))["name"] if free else sbmulti.pick(rows, me)


def write_all(fd, data):
    while data:
        try:
            data = data[os.write(fd, data):]
        except BlockingIOError:      # a pipe its reader made non-blocking (Node does), and it's full
            select.select([], [fd], [])


class Held:
    """Output kept back until the result is known, for HOLD_S or OUT_MAX at most; after that it flows."""

    def __init__(self, hold=HOLD_S):
        self.parts, self.size, self.t0, self.hold, self.flowing = [], 0, time.time(), hold, False

    def __call__(self, kind, data):
        if not self.flowing:
            self.parts.append((kind, data))
            self.size += len(data)
            if time.time() - self.t0 < self.hold and self.size < OUT_MAX:
                return
            self.flush()
            return
        self.write(kind, data)

    def flush(self):
        self.flowing = True
        while self.parts:       # one at a time: a signal in between passes on the rest (run_there)
            self.write(*self.parts.pop(0))

    @staticmethod
    def write(kind, data):
        with contextlib.suppress(BrokenPipeError):      # `CMD | head`: whoever read it has enough
            write_all(1 if kind == b"o" else 2, data)


def run_here(argv, env):
    """The command here, its output passed on and kept: (exit code, output, seconds)."""
    one, t0 = same_output(), time.time()
    p = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if one else subprocess.PIPE)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: p.send_signal(n))
    fds, text = {p.stdout.fileno(): 1}, Tail()
    if not one:
        fds[p.stderr.fileno()] = 2
    ended = None
    while fds:
        ready = select.select(list(fds), [], [], 0.2)[0]
        for fd in ready:
            b = os.read(fd, 65536)
            if b:
                text.add(b)
                try:
                    write_all(fds[fd], b)
                except BrokenPipeError:     # `CMD | head`: the command finds its output closed, as it would without us
                    (p.stdout if fd == p.stdout.fileno() else p.stderr).close()
                    del fds[fd]
            else:
                del fds[fd]
        if p.poll() is not None and not ready:   # something it left running still holds the output open
            ended = ended or time.time()
            if time.time() - ended > 0.3:
                break
    rc = p.wait()
    return (128 - rc if rc < 0 else rc), text.text(), time.time() - t0


def disk_stalled():
    # Use the check queue's short and long windows. Missing readings leave routing alone.
    return sb.read_psi("io", include_recent=True).get("full", 0) >= sbmulti.DISK_FULL_PSI


def main_run(local, argv):
    """argv on the best machine. local: the command line that runs it here."""
    env = dict(os.environ)
    here_env = dict(env, TREEHOUSE_ROUTED="1")

    def stay(why="", env=env):
        if os.environ.get("TREEHOUSE_ROUTE") == "why":
            say(f"runs here: {why}")
        os.execvpe(local[0], local, env)
    home = pwd.getpwuid(os.getuid()).pw_dir
    try:
        cfg = sb.load_config()
        on = kinds_on(cfg, home)
        if not on or not sb.boxes(cfg):
            stay("moving checks is off" if not on else "no other machines")
        job = Job(argv, os.getcwd(), env, home)
        if job.kind not in on:
            stay("not a check that can move" if not job.kind else f"{job.kind} checks don't move")
        env = here_env    # looked at and judged: nothing it starts asks again
        # Don't wait for the machine survey to detect a stalled source.
        # Project searches, fingerprints and routing locks all precede it.
        if disk_stalled():
            stay("this machine is waiting on disk", env)
        if (why := job.stay()):
            if job.root:
                Memory(home).stayed(job, why)
            stay(why, env)
        mem, now = Memory(home), time.time()
        rec, around = mem.command(job.key), surroundings(job.root, job.sub, job.kind)
        good = [m for m in rec.get("machines") or {} if usable(rec, m, around, now)]
    except Exception as e:  # noqa: BLE001 - a problem here never stops the command
        stay(repr(e), here_env)
    if not good:
        sys.exit(run_and_learn(job, mem, local, here_env, around))
    rc = None
    try:
        rows, me = rooms(cfg, job, mem)
        # never timed here with room: whether it's sooner there then isn't known, so it goes only from a fuller machine
        name = choose(rows, good, me) if rec.get("here") else sbmulti.pick([r for r in rows if r["here"] or r["name"] in good], me)
        if name == me and sbmulti.pick([r for r in rows if not tried(rec, r["name"], around, now)], me) != me:
            sys.exit(run_and_learn(job, mem, local, here_env, around))    # room on a machine it doesn't know yet
        if name != me:
            rc = run_there(job, mem, rec, next(r for r in rows if r["name"] == name), local, here_env, around)
    except Lost as e:
        stay(str(e), here_env)
    except Exception as e:  # noqa: BLE001 - before the command ran anywhere, or after its far run came to nothing
        stay(repr(e), here_env)
    if rc is None:
        stay("this machine has the room" if name == me else "", here_env)
    sys.exit(rc)


def run_there(job, mem, rec, row, local, here_env, around=()):
    """The exit code. Raises Lost when it has to run here."""
    name, held, t0 = row["name"], Held(), time.time()
    # copying takes longer on a full machine too, and that is when moving helps most
    full = min(3.0, max(1.0, LOAD / (os.cpu_count() or 1)))
    run = Run(job, name, row["dest"], max(COPY_MIN, usual(rec) * 0.4) * full, out=held)

    def stop(n, _f):
        run.p and run.p.kill()
        with contextlib.suppress(OSError):
            held.flush()        # what it printed so far, as it would have here
        os._exit(128 + n)
    old = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    kept, why = [], ""
    try:
        mem.sent(name)
        rc, text, changed = run.go()
        why = believe(job.kind, rec, job.exact, rc, text)
        if not why:
            kept = run.bring_back(changed)
    except Lost as e:
        why = str(e)
        rc = None
    finally:
        run.close()
        with contextlib.suppress(Exception):
            mem.ended()
        for s, h in old.items():
            signal.signal(s, h)
    took = time.time() - t0
    if not why:
        held.flush()
        for k in kept:
            say(f"{k} changed here while the command ran on {name}: yours is kept, the other one is {k}.treehouse-remote")
        say(f"ran on {name} ({took:.0f} s)")
        with contextlib.suppress(Exception):     # bookkeeping: never worth running a finished command again
            mem.command(job.key, lambda r: r["machines"][name].update(
                s=round(0.7 * r["machines"][name]["s"] + 0.3 * took, 1), runs=r["machines"][name].get("runs", 0) + 1))
        return rc
    if held.flowing:
        say(f"{why}; running it again here, from the start:")
    if rc is None:
        with contextlib.suppress(Exception):
            def lost(r):
                last = r.get("lost") or {}
                r["lost"] = {"m": name, "at": time.time(), "why": why}
                # one slow copy is forgiven: the next has less to do. Otherwise it isn't tried again for LOST_S
                again = why.endswith(SLOW) and not (last.get("why") == why and time.time() - last["at"] < LOST_S)
                if not (why.endswith(BUSY) or again):
                    r["machines"][name].update(clean=False, lost=True, at=time.time(), why=why)
            mem.command(job.key, lost)
        raise Lost(why)
    # the far result isn't taken on trust: this machine's answer is the one that counts, and the two are compared
    hrc, htext, hs = run_here(local, here_env)
    diff = compare(job.kind, (hrc, htext), (rc, text))

    def note(r):
        timed(r, hs, htext)
        if diff:
            r["machines"][name].update(clean=False, why=diff, at=time.time(),
                                       no={"around": around, "at": time.time(), "why": diff})
            r["machines"][name].pop("around", None)
            r["fails_agree"] = 0
            return
        if hrc:
            r["missing"] = sorted({*(r.get("missing") or []), *missing(htext)})[-200:]
            r["fails_agree"] = r.get("fails_agree", 0) + 1
        r["skips"] = dict(list((r.get("skips") or {}).items())[-50:], **{job.exact: skips(htext)})
    with contextlib.suppress(Exception):
        mem.command(job.key, note)
    return hrc


# ---------- learning ----------

def run_and_learn(job, mem, local, here_env, around):
    """The command here; then, in the background, the same on another machine to see whether it gives the same."""
    print_before = None
    with contextlib.suppress(Exception):
        print_before = fingerprint(job.root)
    t0 = time.time()
    rc, text, secs = run_here(local, here_env)
    try:
        # A long run can itself have filled the disk queue. Avoid another
        # fingerprint and manifest walk, and keep the last clean timings.
        if secs >= MIN_S and disk_stalled():
            return rc
        if secs >= MIN_S and mem.command(job.key).get("machines"):    # slower here today: a machine that wasn't sooner may be now
            mem.command(job.key, lambda r: timed(r, secs, text))
        why = f"it takes only {secs:.0f} s here" if secs < MIN_S else f"it ended with {rc}" if rc >= 126 else \
            "it prints too much to compare" if text.startswith(CUT) else \
            "files in the project changed while it ran" if not print_before or print_before != fingerprint(job.root) else ""
        if why:
            mem.stayed(job, why)
        else:
            times = {}
            timed(times, secs, text)
            f = tempfile.NamedTemporaryFile("w", dir=mem.dir, prefix="learn-", suffix=".json", delete=False)
            with f:
                json.dump({"argv": job.argv, "cwd": job.cwd, "rc": rc, "text": text, "s": secs, "times": times,
                           "wrote": wrote(job.root, t0),
                           "print": print_before, "around": around}, f)
            subprocess.Popen([sys.executable, "-I", os.path.abspath(sys.argv[0]), "learn", f.name], cwd="/",
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, env=job.env)
    except Exception:  # noqa: BLE001 - learning is extra
        pass
    return rc


def quick_link(home, dest):
    """Whether 12 MB get there within a second: a wired machine before a roomier one on Wi-Fi."""
    argv = [*ssh_argv(home), dest]
    try:
        for data, limit in ((b"", 8), (bytes(os.urandom(12_000_000)), 1.0)):     # the first one opens the connection
            subprocess.run([*argv, "cat >/dev/null"], input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=limit, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def wrote(root, since):
    """Files the run here left behind (a compiler's or linter's cache, a report). Copied along, they would let the other
    machine start warm where this one started cold: another exit code sometimes, and a time that proves nothing."""
    return [n for n, (_, t) in manifest(root).items() if t >= since * 1e9][:500]


def main_learn(path, only=""):
    """Compare one finished run with two runs of the same files on another machine. Returns what came out of it."""
    with open(path) as f:
        d = json.load(f)
    os.unlink(path)
    os.nice(5)
    home = pwd.getpwuid(os.getuid()).pw_dir
    mem = Memory(home)
    try:
        out = learn(d, home, mem, only)
        why = "" if out.get("machine") else out["why"]
    except Exception as e:  # noqa: BLE001 - the reason is all that's left to keep; the caller writes down the rest
        why = f"the comparison broke off ({type(e).__name__})"
        raise
    finally:
        if why:
            mem.stayed(Job(d["argv"], d["cwd"], dict(os.environ), home), why)
    return out


def learn(d, home, mem, only=""):
    """main_learn's comparison: {"why"} alone when there was none."""
    with contextlib.ExitStack() as locks:
        locks.held = {}
        os.chdir(d["cwd"])
        cfg, job, now = sb.load_config(), Job(d["argv"], d["cwd"], dict(os.environ), home), time.time()
        rec = mem.command(job.key)
        rows, me = rooms(cfg, job, mem)
        rows = [r for r in rows if r["here"] or (r["name"] == only if only else
                                                 not tried(rec, r["name"], d["around"], now))]
        others = [r for r in rows if not r["here"] and r["ok"] and r["score"] >= sbmulti.REMOTE_MIN]
        if not others:
            return {"why": "no other machine has room"}
        others = [r for r in others if learn_lock(mem, r["name"], locks)]
        if not others:
            return {"why": "another comparison is running"}
        others.sort(key=lambda r: (-r["score"], r["name"]))
        row = next((r for r in others if quick_link(home, r["dest"])), None)
        if row is None:
            return {"why": "no link was fast enough to copy the project"}
        for name, lock in locks.held.items():
            if name != row["name"]:
                lock.close()
        out = {"clean": True, "at": now, "around": d["around"], "why": ""}
        with tempfile.TemporaryDirectory(prefix="as-it-was-", dir=mem.dir) as frozen:
            why = freeze(job, d, frozen)
            if why == TOO_BIG:
                out.update(clean=False, why=why)
            elif why:
                return {"why": why}
            else:
                learn_there(job, d, row, frozen, out)

        def note(r):
            r.update(cmd=shlex.join(normal(job.argv))[:200], project=job.name, sub=job.sub, kind=job.kind, at=now)
            r.pop("last", None)
            if not (r.get("here") or r.get("crowded")):
                r.update(d["times"])
            ms = r.setdefault("machines", {})
            ms[row["name"]] = noted(ms.get(row["name"]), out)
            if out["clean"]:
                if d["rc"]:      # it failed the same way in both runs there
                    r["missing"] = sorted({*(r.get("missing") or []), *missing(d["text"])})[-200:]
                    r["fails_agree"] = max(FAILS_AGREE, r.get("fails_agree", 0))
                r["skips"] = dict(list((r.get("skips") or {}).items())[-50:], **{job.exact: skips(d["text"])})
        mem.command(job.key, note)
        return dict(out, machine=row["name"], here=round(d["s"], 1))


def freeze(job, d, to):
    """The files the run here saw, set aside: agents go on editing while it is compared. Dependencies as hard links.
    Returns why that isn't possible, or ""."""
    run = Run(job, "", "", 1800, leave=d.get("wrote") or ())
    try:
        if run.size() > COPY_MAX:
            return TOO_BIG
        subprocess.run(["rsync", "-a", *(f"--exclude={x}" for x in DEPS), *run.rules, job.root + "/", to + "/"],
                       stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=600, preexec_fn=die_with_parent)
        if fingerprint(job.root) != d["print"]:
            return "the project changed before its files were set aside"
        d["rules"] = run.rules
        for at, dirs, files in os.walk(job.root):
            for n in DEPS:
                if n in dirs or n in files:
                    os.makedirs(os.path.join(to, os.path.relpath(at, job.root)), exist_ok=True)
                    subprocess.run(["cp", "-al", os.path.join(at, n), os.path.join(to, os.path.relpath(at, job.root), n)],
                                   stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=600, preexec_fn=die_with_parent)
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
    except subprocess.SubprocessError as e:
        return f"its files couldn't be set aside ({e})"
    finally:
        run.close()
    return ""


def learn_lock(mem, machine, locks):
    """One comparison at a time with each machine: this is extra work, but a long copy over Wi-Fi to one machine must not
    hold up those with the others."""
    lock = locks.enter_context(open(os.path.join(mem.dir, f"learn-{re.sub(r'[^A-Za-z0-9.-]', '_', machine)}.lock"), "w"))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    locks.held[machine] = lock
    return True


def learn_there(job, d, row, frozen, out):
    """Two runs on the other machine compared with the one here, into out."""
    for _ in range(2):      # twice: a flaky command shows itself, and the second copy costs what every later one will
        t0, run = time.time(), Run(job, row["name"], row["dest"], 1800, fresh=True, src=frozen, rules=d["rules"])
        try:
            rc, text, changed = run.go()
        except Lost as e:
            out.update(clean=False, lost=True, why=str(e))
            break
        finally:
            run.close()
        out["s"], out["files"] = round(time.time() - t0, 1), len(changed)
        why = compare(job.kind, (d["rc"], d["text"]), (rc, text))
        if why:
            out.update(clean=False, why=why)
            break


# ---------- the far side ----------

def frame(kind, body=b""):
    write_all(1, kind + len(body).to_bytes(4, "big") + body)


def answer(**d):
    write_all(1, json.dumps(d).encode() + b"\n")


def slot(req, home):
    """A free copy of this project on this machine: (its folder relative to home, its lock, the project folder it was
    last filled from), or (None, None, why not). A run that someone waits
    for only takes one that is filled already, the one last used for the same folder first."""
    found, filling = [], False
    for i in range(SLOTS):
        h = hashlib.sha1(f"route:{req['project']}:{i}".encode()).hexdigest()[:10]
        rel = f".sharedbox/mirror/{req['name']}-{h}"
        full = os.path.join(home, rel)
        try:
            with open(os.path.join(full, "filled")) as f:
                last = f.read()
        except OSError:
            last = None
            with contextlib.suppress(FileNotFoundError), open(os.path.join(full, "lock"), "r+") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    filling = True      # a comparison is copying the project right now
        if last is not None or req.get("fresh"):
            found.append((0 if last == req["root"] else 1 if last is not None else 2, i, rel, full, last))
    for _, _, rel, full, last in sorted(found, key=lambda x: x[:2]):
        os.makedirs(full, mode=0o700, exist_ok=True)
        lock = open(os.path.join(full, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return rel, lock, last
        except OSError:
            lock.close()
    return None, None, BUSY if found or filling else "it has no copy of this project"


def manifest(tree):
    """{file: [size, time]} of everything but dependencies and caches."""
    out, todo = {}, [("", tree)]
    while todo:
        rel, d = todo.pop()
        with contextlib.suppress(OSError):
            for e in os.scandir(d):
                r = f"{rel}{e.name}"
                if e.is_dir(follow_symlinks=False):
                    if e.name not in SKIP_DIRS:
                        todo.append((r + "/", e.path))
                    continue
                st = e.stat(follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                    out[r] = [st.st_size, st.st_mtime_ns]
    return out


def far_env(req, env, home):
    """This machine's surroundings with its home written as the asker's, plus what travelled."""
    out = {k: v.replace(home + "/", req["home"] + "/") for k, v in env.items() if match(k, ENV_FAR)}
    out.update({k: str(v) for k, v in req["env"].items() if match(k, ENV_PASS)})
    out.update(HOME=req["home"], USER=req["user"], LOGNAME=req["user"], TREEHOUSE_ROUTED="1", SHAREDBOX_REMOTE="1",
               XDG_RUNTIME_DIR="/run/treehouse-user", TMPDIR="/tmp")
    out["PATH"] = ":".join(p for p in out.get("PATH", "").split(":") if not p.endswith("/route-bin"))
    return out


# what of the account's own home the tools need, read-only; nothing with a login in it
HOME_TOOLS = (".rustup", ".cargo/bin", ".local/share/uv/python", ".cache/ms-playwright")


def sandbox_argv(req, base, home, env):
    """The command in its own mounts, processes and network: this machine's system read-only, the project at the
    asker's path, an own home and /tmp. No server of this machine can be reached from it, over the network or a socket."""
    a = [*sbsandbox.system_argv(req["host"], req["uid"]), "--bind", f"{base}/tmp", "/tmp", "--dir", "/run/treehouse-user",
         "--bind", f"{base}/out", "/run/treehouse-out", "--ro-bind", f"{base}/passwd", "/etc/passwd",
          "--bind", f"{base}/home", req["home"]]
    for t in HOME_TOOLS:
        a += ["--ro-bind-try", os.path.join(home, t), os.path.join(req["home"], t)]
    for i, d in enumerate(req["links"]):
        a += ["--bind", f"{base}/link{i}", d]
    a += ["--bind", f"{base}/tree", req["root"], "--clearenv"]
    for k, v in sorted(env.items()):
        a += ["--setenv", k, v]
    # the exit code is written down by the shell that waited for the command, and by nothing else
    a += ["--chdir", os.path.normpath(os.path.join(req["root"], req["sub"])), "--", "/bin/sh", "-c",
          '"$@"; echo $? > /run/treehouse-out/rc', "sh", *req["argv"]]
    return ["pasta", "--config-net", "-t", "none", "-u", "none", "-T", "none", "-U", "none", "--no-map-gw", "-q",
            "-D", "none", "--", *a]    # (-D none: it doesn't print about name servers into the command's output)


def check_request(req):
    ok = (req.get("v") == PROTO and re.fullmatch(r"[A-Za-z0-9._-]{1,40}", str(req.get("name")))
          and all(isinstance(req.get(k), str) for k in ("project", "root", "sub", "home", "user", "host"))
          and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", req["host"]) and re.fullmatch(r"[a-z_][a-z0-9_.-]{0,31}", req["user"])
          and all(os.path.isabs(p) and os.path.normpath(p) == p and p.count("/") >= 2
                  for p in (req["root"], req["home"], *req["links"]))
          and not match(req["root"] + "/", ("/nix/*", "/etc/*", "/usr/*", "/run/*", "/proc/*", "/dev/*", "/var/lib/*"))
          and ".." not in req["sub"].split("/") and req["argv"] and all(isinstance(x, str) for x in req["argv"])
          and isinstance(req.get("env"), dict))
    return bool(ok)


def main_serve():
    """One run for the same account on another machine (over ssh, as that account)."""
    home, stdin = pwd.getpwuid(os.getuid()).pw_dir, sys.stdin.buffer
    req = json.loads(stdin.readline() or b"{}")
    try:
        fine = check_request(req)
    except (KeyError, TypeError):
        fine = False
    if not fine:
        return answer(ok=False, why="a different treehouse version there")
    missing = [t for t in ("bwrap", "pasta", "rsync") if not shutil.which(t)]
    if missing:
        return answer(ok=False, why=f"{', '.join(missing)} isn't installed there")
    mine = versions(set(req["tools"]) - {"rustc", "the time zone"}, os.environ.get("PATH", ""))
    odd = [t for t, v in req["tools"].items() if v != mine.get(t)]
    if odd:
        return answer(ok=False, why=f"{odd[0]} isn't the same there")
    disk = os.statvfs(home)
    if req.get("fresh") and disk.f_bavail < DISK_FREE * disk.f_blocks:
        return answer(ok=False, why="its disk is nearly full")
    rel, lock, last = slot(req, home)
    if not rel:
        return answer(ok=False, why=last)
    base = os.path.join(home, rel)
    with lock:
        shutil.rmtree(f"{base}/tmp", ignore_errors=True)
        shutil.rmtree(f"{base}/out", ignore_errors=True)
        for d in ("tree", "home", "tmp", "out", *[f"link{i}" for i in range(len(req["links"]))]):
            os.makedirs(f"{base}/{d}", exist_ok=True)
        with open(f"{base}/passwd", "w") as f:
            f.write(f"root:x:0:0::/root:/bin/sh\n{req['user']}:x:{int(req['uid'])}:100::{req['home']}:/bin/sh\n"
                    "nobody:x:65534:65534::/var/empty:/bin/false\n")
        with open(base + ".used", "w"):
            pass
        if last is not None:      # from no folder in particular until the copying is done: the next one compares contents
            with open(f"{base}/filled", "w"):
                pass
        rust = manifest(f"{base}/tree")
        answer(ok=True, base=rel, other=last != req["root"] and bool(os.listdir(f"{base}/tree")))
        if not stdin.readline():
            return None
        with open(f"{base}/filled", "w") as f:
            f.write(req["root"])
        before = manifest(f"{base}/tree")
        if stale(rust, before, f"{base}/ended"):
            for d, dirs, _ in os.walk(f"{base}/tree"):
                if os.path.isfile(f"{d}/target/CACHEDIR.TAG"):      # Cargo's, not a source folder of that name
                    shutil.rmtree(f"{d}/target", ignore_errors=True)
                dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        answer(ok=True)
        try:
            return serve_command(req, base, home, before)
        finally:
            with open(f"{base}/ended", "w"):
                pass


def stale(old, new, ended):
    """Whether Cargo could take what it built here before for current although a file changed: it goes by time alone, and
    a file edited there while the last run was going on here is older than what that run built."""
    since = (stamp(ended) or [0, 1 << 63])[1] + 5 * 10**9        # 5 s: clocks differ a little
    return any(n not in new or old.get(n) != new[n] and new[n][1] < since for n in {*old, *new})


def serve_command(req, base, home, before):
    env = far_env(req, dict(os.environ), home)
    argv = sandbox_argv(req, base, home, env)
    if shutil.which("heavy"):
        argv = ["heavy", "--", *argv]
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True,
                         stderr=subprocess.STDOUT if req.get("one") else subprocess.PIPE,
                         env=dict(os.environ, SHAREDBOX_REMOTE="1", TREEHOUSE_ROUTED="1"))
    fds = {p.stdout.fileno(): b"o"}
    if not req.get("one"):
        fds[p.stderr.fileno()] = b"e"
    try:
        beat = 0.0
        while fds:
            ready = select.select([*fds, 0], [], [], 1)[0]
            if 0 in ready and not os.read(0, 4096):      # the asking side is gone
                return
            for fd in ready:
                if fd:
                    b = os.read(fd, 65536)
                    if b:
                        frame(fds[fd], b)
                    else:
                        del fds[fd]
            if time.time() - beat > 2:
                beat = time.time()
                frame(b"k")
        p.wait()
        try:
            with open(f"{base}/out/rc") as f:
                rc = int(f.read())
        except (OSError, ValueError):
            frame(b"x", json.dumps({"rc": None, "why": "it was stopped there"}).encode())
            return
        after = manifest(f"{base}/tree")
        changed = [{"p": n, "was": before.get(n), "now": after.get(n)} for n in sorted(before.keys() | after.keys())
                   if before.get(n) != after.get(n)]
        frame(b"x", json.dumps({"rc": rc, "changed": changed}).encode())
        with contextlib.suppress(OSError):       # keep the copy to itself until the files are fetched
            while os.read(0, 4096):
                pass
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
