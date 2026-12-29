"""Which checks a change needs and how one is run, for the merge queue (lib/sbteammerge.py, docs/team-merge.md).

The project's own file FILE names the checks and says which paths need which. It is always read from the commit the target
branch is at, never from the change being checked, and only its commands are ever run: nothing from the board is a command.
Reading is strict. A file that can't be fully understood is an error, not an empty list: an empty list would check nothing.
Stdlib only."""

import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import tomllib

FILE = ".treehouse/checks.toml"
MAX_FILE = 256 * 1024
NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
BRANCH = re.compile(r"(?!.*(?:\.\.|//|@\{|\.lock(?:/|$)|/\.|\.$|/$))[A-Za-z0-9_][A-Za-z0-9._/@+-]{0,120}")
RUNNERS = ("unittest", "pytest", "node", "jest", "vitest", "go", "cargo", "exit-code")
TOP = {"version", "land", "targets", "required", "wide", "first", "shared", "batch", "budget", "flaky", "toolchain", "checks",
       "paths"}
CHECK = {"run", "runner", "dir", "timeout"}
MAX_LOG = 64 << 20
QUEUE_PATIENCE = 6 * 3600     # waiting for a turn on a full machine is not the check's own time

# What everything else is built on: a change here can break any part, whatever the map says about the file itself.
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "deno.lock",
             "Cargo.lock", "poetry.lock", "uv.lock", "pdm.lock", "Pipfile.lock", "requirements*.txt", "go.sum", "go.work.sum",
             "Gemfile.lock", "composer.lock", "flake.lock", "mix.lock", "Package.resolved", "pubspec.lock", "gradle.lockfile")
BUILD = ("package.json", "pnpm-workspace.yaml", "tsconfig*.json", "jsconfig.json", "*.config.js", "*.config.ts", "*.config.mjs",
         "*.config.cjs", "*.config.mts", ".babelrc*", ".npmrc", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini",
         "noxfile.py", "conftest.py", "Pipfile", "Cargo.toml", "rust-toolchain*", "build.rs", "go.mod", "go.work", "Makefile",
         "GNUmakefile", "makefile", "*.mk", "justfile", "CMakeLists.txt", "meson.build", "Dockerfile*", "*.dockerfile",
         "docker-compose*.y*ml", "compose*.y*ml", "flake.nix", "shell.nix", "default.nix", "build.gradle*", "settings.gradle*",
         "gradle.properties", "pom.xml", "Gemfile", "turbo.json", "nx.json", ".gitattributes", ".gitmodules", ".tool-versions",
         ".nvmrc", ".node-version", ".python-version", "BUILD", "BUILD.bazel", "WORKSPACE", "MODULE.bazel")
BUILD_DIRS = (".github/", ".gitlab/", ".cargo/")


class BadMap(ValueError):
    """The project's list of checks can't be used; the text says why."""


# ---------- paths ----------

def glob(pattern):
    """An exact path pattern as a regular expression: `*`, `?` and `[a-z]` stay within one folder, `**` as a whole part
    stands for any number of folders. Raises BadMap for anything that could mean two things."""
    def bad(why):
        raise BadMap(f"the path pattern {pattern!r} {why}")
    if not isinstance(pattern, str) or not pattern:
        bad("is empty")
    if any(ord(c) < 32 for c in pattern) or "\\" in pattern:
        bad("has a character that isn't allowed")
    if pattern.startswith("/") or pattern.endswith("/"):
        bad("must be relative and name files (a whole folder is `folder/**`)")
    parts = pattern.split("/")
    out = ""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part in ("", ".", ".."):
            bad("has an empty part, `.` or `..`")
        if part == "**":
            out += ".+" if last else "(?:[^/]+/)*"
            continue
        if "**" in part:
            bad("uses `**` inside a name")
        j = 0
        while j < len(part):
            c = part[j]
            j += 1
            if c == "*":
                out += "[^/]*"
            elif c == "?":
                out += "[^/]"
            elif c == "[":
                end = part.find("]", j + 1)
                body = part[j:end] if end > 0 else ""
                neg = body[:1] in ("!", "^")
                body = body[1:] if neg else body
                if not re.fullmatch(r"(?:\w-\w|[\w.-])+", body, re.A) or any(a > b for a, b in re.findall(r"(\w)-(\w)", body)):
                    bad("has a `[...]` that isn't a simple set of characters")
                out += "[" + ("^/" if neg else "") + re.sub(r"(?<!\w)-|-(?!\w)|\.", lambda m: "\\" + m.group(), body) + "]"
                j = end + 1
            else:
                out += re.escape(c)
        out += "" if last else "/"
    return re.compile(out, re.S)


def matches(pattern, path):
    return bool(glob(pattern).fullmatch(path))


def broad(path):
    """Why a change of this file is checked widely whatever the map says, or ""."""
    name = path.rsplit("/", 1)[-1]
    if path.startswith(".treehouse/"):
        return "changes the list of checks itself"
    if any(fnmatch.fnmatchcase(name, p) for p in LOCKFILES):
        return "is a lock file"
    if any(fnmatch.fnmatchcase(name, p) for p in BUILD) or path.startswith(BUILD_DIRS):
        return "is build configuration"
    return ""


# ---------- the project's file ----------

def parse(data):
    """The project's list of checks from the file's bytes, fully checked. Raises BadMap."""
    if len(data) > MAX_FILE:
        raise BadMap("the file is too big")
    try:
        d = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as e:
        raise BadMap(f"it isn't valid TOML ({str(e)[:120] or 'nested too deep'})") from None

    def names(key, default=None):
        v = d.get(key, default)
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v) or len(set(v)) != len(v):
            raise BadMap(f"`{key}` must be a list of different names")
        for x in v:
            if x not in checks:
                raise BadMap(f"`{key}` names the check {x!r}, which isn't there")
        return list(v)

    def number(key, default, low, high):
        v = d.get(key, default)
        if type(v) is not int or not low <= v <= high:
            raise BadMap(f"`{key}` must be a whole number from {low} to {high}")
        return v

    def argv(v, what):
        if not isinstance(v, list) or not v or not all(isinstance(x, str) and "\0" not in x for x in v) or not v[0].strip() \
                or v[0].startswith("-"):
            raise BadMap(f"{what} must be a list: the program, then its arguments")
        return list(v)

    if extra := sorted(set(d) - TOP):
        raise BadMap(f"it has a key nobody knows: {extra[0]!r}")
    if type(d.get("version")) is not int or d["version"] != 1:
        raise BadMap("`version` must be 1")
    raw = d.get("checks")
    if not isinstance(raw, dict) or not raw:
        raise BadMap("it names no checks")
    checks = {}
    for name, c in raw.items():
        if not NAME.fullmatch(name):
            raise BadMap(f"the check name {name[:60]!r} isn't usable (small letters, digits, - and _)")
        if not isinstance(c, dict):
            raise BadMap(f"the check {name!r} isn't a table")
        if extra := sorted(set(c) - CHECK):
            raise BadMap(f"the check {name!r} has a key nobody knows: {extra[0]!r}")
        runner, folder, timeout = c.get("runner"), c.get("dir", "."), c.get("timeout", 3600)
        if runner not in RUNNERS:
            raise BadMap(f"the check {name!r} must say its `runner`: {', '.join(RUNNERS)} (exit-code: this program's exit code is proof enough)")
        if not isinstance(folder, str) or not folder or "\0" in folder or folder.startswith("/") or ".." in folder.split("/"):
            raise BadMap(f"the check {name!r} has a `dir` outside the project")
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise BadMap(f"the check {name!r} needs a `timeout` from 1 to 86400 seconds")
        checks[name] = {"run": argv(c.get("run"), f"`run` of the check {name!r}"), "runner": runner,
                        "dir": os.path.normpath(folder), "timeout": timeout}
    land = d.get("land", False)
    if land is not False and land != "push":
        raise BadMap('`land` must be "push" or false')
    targets = d.get("targets", [])
    if not isinstance(targets, list) or not all(isinstance(t, str) and BRANCH.fullmatch(t) for t in targets):
        raise BadMap("`targets` must be a list of branch names")
    if land and not targets:
        raise BadMap("`land` needs `targets`: the branches changes may land on")
    required = names("required", [])
    if not required:
        raise BadMap("`required` must name at least one check: the one every change has to pass")
    flaky = d.get("flaky", "hold")
    if flaky not in ("hold", "allow"):
        raise BadMap('`flaky` must be "hold" or "allow"')
    shared = d.get("shared", [])
    if not isinstance(shared, list):
        raise BadMap("`shared` must be a list of path patterns")
    paths = d.get("paths", {})
    if not isinstance(paths, dict):
        raise BadMap("`paths` must be a table: a path pattern, and the checks it needs")
    rows = []
    for pattern, need in paths.items():
        if not isinstance(need, list) or not all(isinstance(x, str) for x in need):
            raise BadMap(f"the path pattern {pattern!r} needs a list of checks")
        for x in need:
            if x not in checks:
                raise BadMap(f"the path pattern {pattern!r} names the check {x!r}, which isn't there")
        rows.append((pattern, glob(pattern), list(need)))
    tools = d.get("toolchain", [])
    if not isinstance(tools, list):
        raise BadMap("`toolchain` must be a list of commands that print a version")
    return {"land": land, "targets": list(targets), "checks": checks, "required": required, "first": names("first", []),
            "wide": names("wide", list(checks)), "named_wide": "wide" in d, "shared": [(p, glob(p)) for p in shared],
            "batch": number("batch", 16, 1, 50), "budget": number("budget", 12, 1, 100), "flaky": flaky, "paths": rows,
            "toolchain": [argv(t, "each command in `toolchain`") for t in tools]}


# ---------- choosing ----------

def select(conf, changes, wide=()):
    """The checks a change needs: {"checks": names in the order they run, "why": {name: reason}, "wide": reasons for checking
    more than the paths ask for}. changes: [(path, kind)], kind "link" and "module" for a symbolic link and a submodule.
    wide: reasons known beforehand."""
    wide, need = list(wide), {}
    if not changes:
        wide.append("nothing shows which files it changes")
    for path, kind in changes:
        hit = [(p, names) for p, rx, names in conf["paths"] if rx.fullmatch(path)]
        for p, names in hit:
            for n in names:
                need.setdefault(n, f"{path} matches {p}")
        shared = next((p for p, rx in conf["shared"] if rx.fullmatch(path)), None)
        if kind == "link":
            wide.append(f"{path} is a symbolic link")
        elif kind == "module":
            wide.append(f"{path} is another repository inside this one")
        elif why := broad(path):
            wide.append(f"{path} {why}")
        elif shared:
            wide.append(f"{path} is shared by other parts ({shared})")
        elif not hit:
            wide.append(f"no pattern covers {path}")
    why = {n: "runs first for every change" for n in conf["first"]}
    for n, text in need.items():
        why.setdefault(n, text)
    for n in conf["wide"] if wide else ():
        why.setdefault(n, "checked widely")
    for n in conf["required"]:
        why[n] = "required for every change"
    late = set(conf["required"]) - set(conf["first"])
    order = [*(n for n in why if n not in late), *(n for n in why if n in late)]
    same = {}
    for n in order:
        c = conf["checks"][n]
        same.setdefault(json.dumps([c["run"], c["dir"], c["runner"]]), []).append(n)
    for names in same.values():       # one command under several names runs once, as the required one if one is
        keep = next((n for n in names if n in conf["required"]), names[0])
        for n in names:
            if n != keep:
                order.remove(n)
                why[keep] += f"; also as {n}"
    return {"checks": order, "why": {n: why[n] for n in order}, "wide": wide}


def fingerprint(conf, names):
    """What exactly is run: a green result counts only for the same commands."""
    return _sum([[n, conf["checks"][n]] for n in names])


def versions(conf, tree):
    """What the project's version commands say, asked in the candidate itself: they may be files of the project. None when one
    fails, because then nobody knows what a result would be worth later."""
    rows = []
    for cmd in conf["toolchain"]:
        with tempfile.TemporaryFile() as f:
            try:
                p = subprocess.Popen(cmd, cwd=tree, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, env=environment(),
                                     start_new_session=True)
            except OSError:
                return None
            try:
                code = p.wait(60)
            except subprocess.TimeoutExpired:
                code = -1
            finally:
                _end(p.pid)
                p.wait()
            f.seek(0)
            if code:
                return None
            rows.append([cmd, hashlib.sha256(f.read(1 << 20)).hexdigest()])
    return _sum(rows)


def toolchain(conf, names, said):
    """What the checks are run with. Another compiler or interpreter is another result. said: from versions()."""
    rows = [platform.system(), platform.machine(), said]
    for n in names:
        prog = conf["checks"][n]["run"][0]
        if "/" not in prog and (found := shutil.which(prog)):
            real = os.path.realpath(found)
            st = os.stat(real)
            rows.append([real, st.st_size, st.st_mtime_ns])
        else:
            rows.append(prog)
    return _sum(rows)


def _sum(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


# ---------- running ----------

def environment():
    """The caller's environment without what would point git at another repository. A candidate is a private folder of this
    machine and its toolchain is part of the result, so the check queue may not send its checks to another machine."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(TREEHOUSE_ROUTE="local", TREEHOUSE_HEAVY_HERE="1")
    return env


ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# How many tests really passed, by the runner's own words. A skipped test shows nothing.
PASSED = {"pytest": r"^=*\s*(?:\d+ [a-z]+, )*(\d+) passed\b.* in [\d.]+s", "node": r"^(?:#|\u2139) pass (\d+)$",
          "cargo": r"^test result: \w+\. (\d+) passed;", "jest": r"^Tests:\s.*?\b(\d+) passed", "vitest": r"^\s*Tests\s.*?\b(\d+) passed",
          "go": r"^\s*--- PASS: ()"}


# The runner's own word that something failed. It counts whatever the exit code is.
FAILED = {"unittest": r"^FAILED \(", "pytest": r"^=*\s*(?:\d+ [a-z]+, )*[1-9]\d* (?:failed|errors?)\b.* in [\d.]+s",
          "node": r"^(?:#|\u2139) fail [1-9]", "jest": r"^(?:Tests|Test Suites):\s.*?\b[1-9]\d* failed", "cargo": r"^test result: FAILED",
          "vitest": r"^\s*(?:Tests|Test Files)\s.*?\b[1-9]\d* failed", "go": r"^\s*--- FAIL: |^FAIL\b"}
# The runner's own line for an empty run. Not the same words somewhere in a test's output.
EMPTY = {"unittest": r"^(?:NO TESTS RAN|Ran 0 tests in .*)$", "pytest": r"^=*\s*(?:no tests ran|\d+ deselected).* in [\d.]+s",
         "jest": r"^No tests found, exiting with code \d+$", "vitest": r"^No test files found, exiting with code \d+$"}


def executed(runner, out):
    """How many tests passed; None when the output doesn't say."""
    if runner == "unittest":
        ran, skipped = re.findall(r"^Ran (\d+) tests? in ", out, re.M), re.findall(r"^(?:OK|FAILED) \(.*?\bskipped=(\d+)", out, re.M)
        return max(0, sum(map(int, ran)) - sum(map(int, skipped))) if ran else None
    found = re.findall(PASSED[runner], out, re.M)
    return sum(int(x or 1) for x in found) if found else None


def judge(runner, code, out):
    """(outcome, why) from a runner's own exit code and output. Outcomes: passed, failed, empty (nothing shows that a test ran),
    timeout, stopped (the machine ended it, so it says nothing about the change)."""
    out = ANSI.sub("", out)
    if code and re.search(r"^\[treehouse\] (?:this job was stopped|the machine, or all heavy jobs)", out, re.M):
        return "stopped", "the machine ran out of memory for it"
    if code == 124:
        return "timeout", "it took longer than its time limit"
    failed = runner in FAILED and re.search(FAILED[runner], out, re.M)
    if not failed and code in {"pytest": (5,), "unittest": (5,), "jest": (1,), "vitest": (1,)}.get(runner, ()) \
            and re.search(EMPTY[runner], out, re.M) and not executed(runner, out):
        return "empty", "it found no tests to run"
    if code:
        what = {126: "its program can't be run", 127: "its program isn't there"}.get(code)
        if runner == "pytest":
            what = what or {2: "the tests couldn't be loaded, or were interrupted", 3: "pytest itself failed",
                            4: "pytest couldn't start with these files"}.get(code)
        if code < 0 or code > 128:
            what = what or f"it was ended by signal {-code if code < 0 else code - 128}"
        return "failed", what or f"exit code {code}"
    if runner == "exit-code":
        return "passed", ""
    if failed:
        return "failed", "its output says that something failed, though its exit code doesn't"
    n = executed(runner, out)
    if n:
        return "passed", ""
    if n == 0:
        return "empty", "no test in it ran, they were all skipped or there are none"
    return "empty", "nothing in its output shows that a test passed" + (" (go test shows it with -v)" if runner == "go" else "")


def _end(session):
    """End what a check left running: everything still in the session it was started in."""
    for n in range(12):       # asked first, about three seconds to finish, then stopped
        found = False
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/stat", errors="replace") as f:
                    rest = f.read().rpartition(")")[2].split()
                if rest[0] not in "ZX" and int(rest[3]) == session:
                    os.kill(int(pid), signal.SIGKILL if n > 9 else signal.SIGTERM if n == 0 else 0)
                    found = True
            except (OSError, ValueError, IndexError):
                continue
        if not found:
            return
        time.sleep(0.3)


def inside(tree, folder):
    """The folder a check runs in, or None when it isn't a real folder of this tree (a link could lead anywhere)."""
    path = tree
    for part in [p for p in folder.split("/") if p not in ("", ".")]:
        path = os.path.join(path, part)
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return None
        except OSError:
            return None
    return path


def run(name, check, tree, log, keep=()):
    """Run one check in a checked-out candidate, as this account, through `heavy` where that is installed. Its output goes
    to the file `log`. keep: open files it inherits. Returns {"check", "outcome", "why", "code", "secs"}."""
    began = time.monotonic()

    def done(outcome, why, code=None):
        return {"check": name, "outcome": outcome, "why": why, "code": code, "secs": round(time.monotonic() - began, 1)}
    cwd = inside(tree, check["dir"])
    if cwd is None:
        return done("failed", f"the folder {check['dir']} isn't there")
    cmd = list(check["run"])
    # The time limit starts when the check does, not when it joins the queue, so it goes inside.
    limit = shutil.which("timeout")
    if not limit:
        return done("stopped", "this machine has no `timeout` program to hold it to its time limit")
    cmd = [limit, "--kill-after=15", str(check["timeout"]), *cmd]
    heavy = shutil.which("heavy")
    if heavy:
        cmd = [heavy, "--", *cmd]
    most = check["timeout"] + (QUEUE_PATIENCE if heavy else 30)
    with open(log, "wb") as f:
        try:
            p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                 env=environment(), start_new_session=True, pass_fds=keep)
        except OSError:
            return done("failed", "its program can't be started", 127)
        ended = ""
        try:
            while True:
                try:
                    p.wait(1)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() - began > most:
                        ended = "timeout", "it took longer than its time limit"
                    elif os.fstat(f.fileno()).st_size > MAX_LOG:
                        ended = "failed", "it wrote far too much output"
                    if ended:
                        break
        finally:
            _end(p.pid)
            p.wait()
    if ended:
        return done(*ended, p.returncode)
    with open(log, errors="replace") as f:
        outcome, why = judge(check["runner"], p.returncode, f.read(MAX_LOG))
    return done(outcome, why, p.returncode)
