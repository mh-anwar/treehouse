"""Which checks a change needs and how one is run, for the merge queue (lib/sbteammerge.py, docs/team-merge.md).

The project's own file FILE names the checks and says which paths need which. It is always read from the commit the target
branch is at, never from the change being checked, and only its commands are ever run: nothing from the board is a command.
Reading is strict. A file that can't be fully understood is an error, not an empty list: an empty list would check nothing.
Stdlib only."""

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import tomllib
import xml.etree.ElementTree as ET

FILE = ".treehouse/checks.toml"
MAX_FILE = 256 * 1024
NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
BRANCH = re.compile(r"(?!.*(?:\.\.|//|@\{|\.lock(?:/|$)|/\.|\.$|/$))[A-Za-z0-9_][A-Za-z0-9._/@+-]{0,120}")
RUNNERS = ("unittest", "pytest", "node", "jest", "vitest", "go", "exit-code")
TOP = {"version", "land", "targets", "required", "wide", "first", "shared", "batch", "budget", "flaky", "checks",
       "paths"}
CHECK = {"run", "runner", "dir", "timeout"}
FORMS = {"go": "go test ...", "node": "node --test ...", "unittest": "python3 -m unittest ..."}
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
        run = argv(c.get("run"), f"`run` of the check {name!r}")
        fits = {"go": lambda: os.path.basename(run[0]) == "go" and run[1:2] == ["test"], "unittest": lambda: ("-m", "unittest") in zip(run, run[1:]),
                "node": lambda: os.path.basename(run[0]) == "node" and "--test" in run}
        if runner in fits and not fits[runner]():
            raise BadMap(f"the check {name!r} has to start its runner itself ({FORMS[runner]}), so that it can be asked for its results")
        if not isinstance(folder, str) or not folder or "\0" in folder or folder.startswith("/") or ".." in folder.split("/"):
            raise BadMap(f"the check {name!r} has a `dir` outside the project")
        if type(timeout) is not int or not 1 <= timeout <= 86400:
            raise BadMap(f"the check {name!r} needs a `timeout` from 1 to 86400 seconds")
        checks[name] = {"run": run, "runner": runner,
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
    return {"land": land, "targets": list(targets), "checks": checks, "required": required, "first": names("first", []),
            "wide": names("wide", list(checks)), "shared": [(p, glob(p)) for p in shared],
            "batch": number("batch", 16, 1, 50), "budget": number("budget", 12, 1, 100), "flaky": flaky, "paths": rows}


# ---------- choosing ----------

def in_order(conf, names):
    """These checks in the project's own order, the only one there is: its first steps, the others as its file lists them, and
    what every change needs last. A later one may rest on what an earlier one made."""
    every = [*conf["first"], *(n for n in conf["checks"] if n not in conf["required"]), *conf["required"]]
    return [n for n in dict.fromkeys(every) if n in names]


def select(conf, changes, wide=(), also=()):
    """The checks a change needs: {"checks": names in the order they run, "why": {name: reason}, "covers": the names they stand for,
    "wide": reasons for checking more than the paths ask for}. also: checks that have to be among them, not where. changes: [(path, kind)], kind "link" and "module" for a symbolic link and a submodule.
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
    for n in also:
        why.setdefault(n, "it failed before, on these files or on the target's")
    same, order = {}, []
    for n in in_order(conf, why):
        c = conf["checks"][n]
        same.setdefault(json.dumps([c["run"], c["dir"], c["runner"]]), []).append(n)
    for names in same.values():       # one command under several names runs once, in the earliest of their places
        keep = next((n for n in names if n in conf["required"]), names[0])
        order.append(keep)
        why[keep] += "".join(f"; also as {n}" for n in names if n != keep)
    return {"checks": order, "why": {n: why[n] for n in order}, "covers": sorted(why), "wide": wide}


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
HERE = os.path.dirname(os.path.abspath(__file__))
OURS, PLUGIN = os.path.join(HERE, "sbteamunit.py"), "sbteampytest"


def asking(check, out):
    """The check's command, asked to write its results for machines to the file `out` as well. What a runner prints for people is
    never read: every one words it differently, and a test can print the same."""
    run, runner = check["run"], check["runner"]
    if runner == "pytest":
        return [*run, "-p", PLUGIN]
    if runner == "go":              # on its standard output, which goes to the file
        return [*run[:2], "-json", *run[2:]]
    if runner == "node":
        return [run[0], "--test-reporter=spec", "--test-reporter-destination=stdout", "--test-reporter=junit",
                f"--test-reporter-destination={out}", *run[1:]]
    if runner == "jest":
        return [*run, "--json", f"--outputFile={out}"]
    if runner == "vitest":
        return [*run, "--reporter=default", "--reporter=json", f"--outputFile.json={out}"]
    if runner == "unittest":
        i = next(i for i, two in enumerate(zip(run, run[1:])) if two == ("-m", "unittest"))
        return [*run[:i], OURS, out, *run[i + 2:]]
    return list(run)


def _with_plugin(env, out):
    """pytest finds its plugins by name. Ours goes to a folder of its own, so that nothing else of treehouse can be imported there."""
    folder = f"{out}.plugin"
    os.makedirs(folder)
    shutil.copyfile(os.path.join(HERE, f"{PLUGIN}.py"), os.path.join(folder, f"{PLUGIN}.py"))
    return {**env, "TREEHOUSE_RESULTS": out, "PYTHONPATH": os.pathsep.join(filter(None, [folder, env.get("PYTHONPATH")]))}


def _result(out):
    """What a check left in its result file. Tests can put anything in its place."""
    fd = os.open(out, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a file")
        return f.read(MAX_LOG)


def counted(runner, out, cwd):
    """(tests that passed, tests that failed) from a runner's results, or None without any. Only tests without further ones inside
    count, and only the word "passed": not skipped, still to do or expected to fail."""
    try:
        data = _result(out)
        if runner in ("unittest", "pytest"):
            d = json.loads(data)
            return int(d["passed"]), int(d["failed"])
        if runner in ("jest", "vitest"):
            d = json.loads(data)
            said = [t["status"] for f in d["testResults"] for t in f["assertionResults"]]
            # A file that can't even be loaded has no tests to name. It shows in its own state and in the whole.
            return said.count("passed"), said.count("failed") + sum(f["status"] == "failed" for f in d["testResults"]) + (d["success"] is not True)
        if runner == "go":
            ends, none = {}, set()
            for ev in map(json.loads, filter(lambda ln: ln.startswith(b"{"), data.splitlines())):
                pkg, test = ev.get("Package"), ev.get("Test")
                if ev.get("Action") in ("pass", "fail", "skip"):
                    ends[pkg, test or ""] = ev["Action"]
                elif str(ev.get("Output")).strip() == "testing: warning: no tests to run":     # the filter left only empty shells
                    none.add(pkg)
            shells = {(pkg, test[:i]) for pkg, test in ends for i, c in enumerate(test) if c == "/"}
            return (sum(v == "pass" and bool(k[1]) and k not in shells and k[0] not in none for k, v in ends.items()),
                    sum(v == "fail" for v in ends.values()))
        passed = failed = 0
        for t in ET.fromstring(data).iter("testcase"):
            words = {x.tag for x in t}
            # Node lists a file in which no test was found as a test with the file's own name.
            shell = t.get("file") == os.path.join(os.path.realpath(cwd), t.get("name", ""))
            failed += bool(words & {"failure", "error"})
            passed += not words & {"failure", "error", "skipped"} and not shell
        return passed, failed
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, ET.ParseError):
        return None


def judge(runner, code, log, out, cwd):
    """(outcome, why): passed, failed, or stopped when the machine ended it, which says nothing about the change."""
    if code and re.search(r"^\[treehouse\] (?:this job was stopped|the machine, or all heavy jobs)", ANSI.sub("", log), re.M):
        return "stopped", "the machine ran out of memory for it"
    if code == 124:
        return "failed", "it took longer than its time limit"
    if code < 0 or code > 128:
        return "failed", f"it was ended by signal {-code if code < 0 else code - 128}"
    if code:
        return "failed", {126: "its program can't be run", 127: "its program isn't there"}.get(code) or f"exit code {code}"
    if runner == "exit-code":
        return "passed", ""
    said = counted(runner, out, cwd)
    if said is None:
        return "failed", "it left no results that can be read"
    if said[1]:
        return "failed", "its results name a test that failed, though its exit code doesn't"
    return ("passed", "") if said[0] else ("failed", "no test in it passed: there are none, or they were skipped or expected to fail")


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
    to the file `log`, its results for machines beside it. keep: open files it inherits. Returns {"check", "outcome", "why", "code", "secs"}."""
    began = time.monotonic()

    def done(outcome, why, code=None):
        return {"check": name, "outcome": outcome, "why": why, "code": code, "secs": round(time.monotonic() - began, 1)}
    cwd = inside(tree, check["dir"])
    if cwd is None:
        return done("failed", f"the folder {check['dir']} isn't there")
    out = f"{log}.result"
    cmd, env = asking(check, out), environment()
    if check["runner"] == "pytest":
        env = _with_plugin(env, out)
    # The time limit starts when the check does, not when it joins the queue, so it goes inside.
    limit = shutil.which("timeout")
    if not limit:
        return done("stopped", "this machine has no `timeout` program to hold it to its time limit")
    cmd = [limit, "--kill-after=15", str(check["timeout"]), *cmd]
    heavy = shutil.which("heavy")
    if heavy:
        cmd = [heavy, "--", *cmd]
    most = check["timeout"] + (QUEUE_PATIENCE if heavy else 30)
    events = open(out, "xb") if check["runner"] == "go" else contextlib.nullcontext()
    with open(log, "wb") as f, events as g:
        try:
            p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=g or f, stderr=f if g else subprocess.STDOUT,
                                 env=env, start_new_session=True, pass_fds=keep)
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
                        ended = "failed", "it took longer than its time limit"
                    elif any(os.fstat(x.fileno()).st_size > MAX_LOG for x in (f, g) if x):
                        ended = "failed", "it wrote far too much output"
                    if ended:
                        break
        finally:
            _end(p.pid)
            p.wait()
    if ended:
        return done(*ended, p.returncode)
    with open(log, "a+", errors="replace") as f:
        if g:                           # for people, what the events say
            with contextlib.suppress(OSError, ValueError, TypeError):
                f.write("".join(json.loads(ln).get("Output", "") for ln in _result(out).splitlines() if ln.startswith(b"{")))
        f.seek(0)
        text = f.read(MAX_LOG)
    return done(*judge(check["runner"], p.returncode, text, out, cwd), p.returncode)
