"""A helper agent that starts a whole test suite is told once that testing its own change is usually enough.

When one job is split over many agents, each tends to run the project's whole suite on code that isn't combined yet
(docs/repeated-checks.md has the numbers, and why results aren't reused instead). lib/sharedbox-cmd-guard, which already
sees each shell command Claude Code starts, asks note() here and hands the line to the agent next to the command's
result. The command itself isn't stopped, delayed or changed, and nothing goes into its output.

Silent unless all of it is certain:
- a helper (helper): a Claude Code subagent, or a T3 delegate running Claude Code. Threads people or agents open as work
  of their own aren't; Codex has no such hook;
- a whole suite (suite_dir): a known test command in which every word is known to select nothing. A file, a filter or
  any word not listed here means silence;
- not told before in this session, and not turned off.

Off: `box suite-note off` (the account), `box suite-note off --project` (this project and its worktrees),
TREEHOUSE_SUITE_NOTE=off in front of one command. Stdlib only; the hook imports it only for commands that name a test tool.
"""

import hashlib
import json
import os
import re
import shlex
import time

LINE = ("[treehouse] You got this task from another agent, so testing what you changed is usually enough: the agent that "
        "combines the work runs the whole suite once. If the project's rules, the user or your brief ask for a full run, "
        "or you are the one combining, that wins. This run goes on as normal; you won't be told again.")
KEEP_DAYS = 30
VAR = "TREEHOUSE_SUITE_NOTE"

# ---------- is it a whole suite? ----------

ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
SCRIPTS = {"test", "tests", "test:all", "test:run", "test:ci"}
WHOLE_DIRS = {".", "./", "tests", "tests/", "./tests", "test", "test/", "./test"}
# words that select no tests, by themselves or with the value after "="; VALUED take the next word as their value
PLAIN = re.compile(
    r"^(-q+|-v+|-x|-s|-b|-f|-i|-l|-r[a-zA-Z]+|-n\d+|-nauto|-race|-count=\d+|-timeout=\w+|-j\d+"
    r"|--(quiet|verbose|silent|run|coverage|no-coverage|coverage=\w+|color|no-color|colors|color=\w+|bail|bail=\d+|ci|runInBand|passWithNoTests"
    r"|no-header|no-summary|exitfirst|maxfail=\d+|tb=\w+|durations=\d+|forceExit|detectOpenHandles|no-cov"
    r"|reporter=[\w./-]+|pool=\w+|maxWorkers=\d+%?|workers=\d+|numprocesses=\w+|testTimeout=\d+|test-timeout=\d+"
    r"|release|workspace|all|all-features|all-targets|no-fail-fast|locked|offline|frozen|nocapture|test-threads=\d+|test-reporter=\w+))$")
VALUED = {"--reporter", "--tb", "-n", "-j", "--maxWorkers", "--workers", "--jobs", "--durations", "--maxfail", "--pool", "--color",
          "--testTimeout", "-timeout", "--test-threads", "--test-reporter"}
UV_VALUED = {"--with", "--extra", "--group", "--python", "-p", "--project", "--directory"}
UV_PLAIN = {"--frozen", "--locked", "--no-sync", "-q", "--quiet", "--all-extras", "--all-groups", "--no-project", "--isolated"}


def _selects_nothing(args, dirs=()):
    i = 0
    while i < len(args):
        a = args[i]
        if a in VALUED:
            if i + 1 >= len(args) or args[i + 1].startswith("-"):
                return False
            i += 2
            continue
        if a != "--" and a not in dirs and not PLAIN.match(a):
            return False
        i += 1
    return True


def _unwrap(w):
    """The words without what only surrounds the command: variables, heavy, timeout, uv run, npx..."""
    for _ in range(8):
        while w and ASSIGN.match(w[0]):
            w = w[1:]
        exe = os.path.basename(w[0]) if w else ""
        if exe in ("time", "env", "nice", "exec") and len(w) > 1 and not w[1].startswith("-"):
            w = w[1:]
        elif exe == "timeout" and len(w) > 2 and re.fullmatch(r"[\d.]+[smhd]?", w[1]):
            w = w[2:]
        elif exe == "heavy":
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[2:] if w[0] in ("-m", "-w") else w[1:]
        elif exe == "uv" and w[1:2] == ["run"]:
            w = w[2:]
            while w and w[0].startswith("-"):
                if w[0] in UV_VALUED:
                    w = w[2:]
                elif w[0] in UV_PLAIN:
                    w = w[1:]
                else:
                    return []
        elif exe == "poetry" and w[1:2] == ["run"]:
            w = w[2:]
        elif exe in ("npx", "bunx", "pnpx"):
            w = w[1:]
            while w and w[0] in ("-y", "--yes", "--no-install", "--"):
                w = w[1:]
        elif exe in ("npm", "pnpm", "yarn", "bun") and w[1:2] and w[1] in ("exec", "x", "dlx"):
            w = w[2:]
            while w and w[0] == "--":
                w = w[1:]
        elif exe in ("pnpm", "yarn") and w[1:2] and w[1] in ("vitest", "jest", "mocha", "playwright"):
            w = w[1:]
        else:
            break
    return w


def is_suite(words):
    """Whether these words start a project's whole test suite. Anything not recognised: False."""
    w = _unwrap(words)
    if not w:
        return False
    exe, a = os.path.basename(w[0]), w[1:]
    if exe in ("npm", "pnpm", "yarn", "bun"):
        while a and a[0] in ("-s", "--silent", "-C", "--prefix"):
            a = a[2:] if a[0] in ("-C", "--prefix") else a[1:]
        if a[:1] == ["run"]:
            a = a[1:]
        return bool(a) and (a[0] in SCRIPTS or exe == "npm" and a[0] == "t") and _selects_nothing(a[1:])
    if re.match(r"^python(\d(\.\d+)?)?$", exe):
        while a and a[0] in ("-B", "-u", "-I", "-s"):
            a = a[1:]
        if a[:1] != ["-m"] or len(a) < 2:
            return False
        exe, a = a[1], a[2:]
        if exe == "unittest":
            if a[:1] == ["discover"]:
                a = a[1:]
                while a and a[0] in ("-s", "-t", "--start-directory", "--top-level-directory"):
                    if a[1:2] and a[1] in WHOLE_DIRS:
                        a = a[2:]
                    else:
                        return False
                return _selects_nothing(a, WHOLE_DIRS) and "-s" not in a
            return all(x in ("-v", "-q", "-b", "-f") for x in a)
        if exe != "pytest":
            return False
    if exe in ("pytest", "py.test"):
        return _selects_nothing(a, WHOLE_DIRS)
    if exe in ("vitest", "jest"):
        return _selects_nothing(a[1:] if exe == "vitest" and a[:1] == ["run"] else a)
    if exe == "mocha":
        return _selects_nothing(a)
    if exe == "playwright":
        return a[:1] == ["test"] and _selects_nothing(a[1:])
    if exe == "node":
        return a[:1] == ["--test"] and _selects_nothing(a[1:])
    if exe == "cargo":
        a = a[1:] if a and a[0].startswith("+") else a
        return (a[:1] in (["test"], ["t"]) and _selects_nothing(a[1:])) or \
            (a[:2] == ["nextest", "run"] and _selects_nothing(a[2:]))
    if exe == "go":
        return a[:1] == ["test"] and "./..." in a and _selects_nothing(a[1:], {"./..."})
    if exe == "make":
        return a == ["test"]
    return False


def segments(cmd):
    """The simple commands in a shell line, as words without redirections. ValueError: it can't be read."""
    lex = shlex.shlex(re.sub(r"(?<!\\)\n", " ; ", cmd.replace("\\\n", " ")), posix=True, punctuation_chars=True)
    lex.commenters, lex.whitespace_split = "", True
    out, cur, skip = [], [], False
    for t in lex:
        if skip:
            skip = False
        elif t and set(t) <= set("<>&|") and set(t) & set("<>"):
            if cur and cur[-1].isdigit():
                cur.pop()
            skip = True
        elif t and set(t) <= set("();<>|&"):
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    return [s for s in [*out, cur] if s]


def suite_dir(cmd, cwd):
    """The folder in which a shell command starts a whole suite, or None."""
    if len(cmd) > 20000:
        return None
    d = cwd or "."
    for w in segments(cmd):
        if any(x == f"{VAR}=off" for x in w):
            return None
        if w[0] == "cd" and len(w) == 2:
            d = os.path.join(d, os.path.expanduser(w[1]))
        elif is_suite(w):
            return d
    return None


# ---------- is it a helper? ----------

def t3_delegate(thread, home, env):
    """Whether T3 says another machine's agent delegated this thread. Threads opened as work of their own have no
    delegatedFrom."""
    import sqlite3
    from urllib.parse import quote
    db = os.path.join(env.get("T3CODE_HOME") or os.path.join(home, ".t3"), "userdata", "statev2.sqlite")
    con = sqlite3.connect(f"file:{quote(db)}?mode=ro", uri=True, timeout=0.1)
    try:
        row = con.execute("SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread,)).fetchone()
    finally:
        con.close()
    return bool(row and isinstance(json.loads(row[0]).get("delegatedFrom"), dict))


def helper(ev, home, env):
    """A name for this agent, the same in all of its session, when it certainly got its task from another agent; else ""."""
    if ev.get("agent_id"):      # Claude Code sets it for commands of a subagent only
        return f"{ev.get('session_id')}:{ev['agent_id']}"
    thread = env.get("T3CODE_THREAD_ID") or ""
    if thread.startswith("thread:delegated-task:") or thread.startswith("mcp:launch:") and t3_delegate(thread, home, env):
        return thread
    return ""


# ---------- told once, and the switches ----------

def folder(home):
    return os.path.join(home, ".sharedbox", "suite-note")


def project_of(path):
    """The project's Git folder, the same for all of its worktrees; the folder itself outside Git."""
    d = path = os.path.realpath(path)
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(g):
            return g
        if os.path.isfile(g):
            with open(g) as f:
                g = os.path.join(d, f.read().partition("gitdir:")[2].strip())
            try:
                with open(os.path.join(g, "commondir")) as f:
                    g = os.path.join(g, f.read().strip())
            except FileNotFoundError:
                pass
            return os.path.realpath(g)
        if d == os.path.dirname(d):
            return path
        d = os.path.dirname(d)


def off_list(home):
    """What is turned off: "all" and projects' Git folders."""
    try:
        with open(os.path.join(folder(home), "off")) as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


def first_time(home, who):
    """Marks this session as told; False when it was already."""
    d = folder(home)
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.close(os.open(os.path.join(d, "told-" + hashlib.sha256(who.encode()).hexdigest()[:24]), os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    for e in os.scandir(d):
        if e.name.startswith("told-") and e.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
            os.unlink(e.path)
    return True


def note(ev, cmd, home, env):
    """The line for this shell command, or "". The caller treats any exception as ""."""
    if env.get(VAR) == "off":
        return ""
    if not (ev.get("agent_id") or env.get("T3CODE_THREAD_ID")):
        return ""
    d = suite_dir(cmd, ev.get("cwd"))
    who = helper(ev, home, env) if d else ""
    if not who:
        return ""
    off = off_list(home)
    if "all" in off or off and project_of(d) in off:
        return ""
    return LINE if first_time(home, who) else ""


# ---------- box suite-note ----------

def cmd_suite_note(home, a):
    what = project_of(os.getcwd()) if a.project else "all"
    off = off_list(home)
    if a.op != "status":
        new = [x for x in off if x != what] + ([what] if a.op == "off" else [])
        os.makedirs(folder(home), mode=0o700, exist_ok=True)
        path = os.path.join(folder(home), "off")
        with open(f"{path}.{os.getpid()}", "w") as f:
            f.write("".join(x + "\n" for x in new))
        os.replace(f"{path}.{os.getpid()}", path)
        off = new
    print("Helper agents aren't reminded: turned off for all your projects. Turn it on: box suite-note on" if "all" in off else
          "A helper agent that starts a whole test suite is told once that testing its own change is usually enough. "
          "Nothing is stopped or changed.")
    for x in off:
        if x != "all":
            print(f"  Off for {x.removesuffix('/.git')}")


def add_parsers(s, home):
    x = s.add_parser("suite-note", help="the reminder helper agents get when they start a whole test suite (on | off, --project)")
    x.add_argument("op", nargs="?", default="status", choices=["status", "on", "off"])
    x.add_argument("--project", action="store_true", help="only this project and its worktrees")
    x.set_defaults(fn=lambda a: cmd_suite_note(home, a))
