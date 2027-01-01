"""Which processes are coding agents, and when an agent last worked on a project: the one answer every part of
treehouse uses (busy agents before a reboot or a cleanup, the database idle stop, telemetry, `box running`, the
dashboard's agent counts, the cleanup rules in lib/sbsweep.py and the out-of-memory guard's list).

Before this module each of those kept its own list, and they disagreed: some knew Antigravity and Gemini, others
didn't, so a machine could restart or stop a database under an Antigravity session it couldn't see.

An agent is recognised by its process name (comm, at most 15 characters, what the kernel and the OOM tools see)
or by its command line: native agents run as their own binary (claude, codex, antigravity), Node-based ones as
`node .../@google/gemini-cli/...` (Node 24 names its main thread MainThread, so their comm says nothing). Only
whole path parts match: a Nix store path that happens to contain "agy" is not Antigravity.

Stdlib only. Nothing here kills or changes anything.
"""

import hashlib
import heapq
import os
import re
import stat

# process name -> agent. bin/sharedbox-agent-guard's AGENTS list and earlyoom's --avoid list (lib/sharedbox-tune)
# must name every native one (tests/test_agents.py checks).
AGENT_COMMS = {"claude": "claude", "claude.exe": "claude", "codex": "codex", "codex-exec": "codex",
               "opencode": "opencode", "antigravity": "antigravity", "agy": "antigravity", "gemini": "gemini",
               "aider": "aider", "cursor-agent": "cursor", "goose": "goose", "amp": "amp"}
# agents that are their own binary (comm is theirs), the ones the OOM guard and earlyoom can protect by name
NATIVE_COMMS = ("claude", "claude.exe", "codex", "codex-exec", "opencode", "antigravity", "agy")
# T3 itself: not an agent (it never counts as busy), but protected from the OOM killer like one
T3_COMMS = ("t3", "t3-resource-mon")
GUARD_COMMS = NATIVE_COMMS + ("gemini", "aider", "cursor-agent") + T3_COMMS

_NAMES = "claude|codex|opencode|gemini|antigravity|agy|aider|cursor-agent"
ARGV_RE = re.compile(r"(?:^|/)(" + _NAMES + r")(?:\.m?js|\.exe)?$")
PKG_RE = re.compile(r"/(claude)-code/|/@anthropic-ai/(claude)-agent-sdk/|/@openai/(codex)/|/@(opencode)/|/(opencode)-ai/|/@google/(gemini)-cli/|"
                    r"/google\+(antigravity)/|/anthropic-ai\+(claude)-code/|/openai\+(codex)/|/opencode\+cli/")
# T3 names the scope of each agent session it starts after the provider: t3code-<provider>-<id>.scope
T3_SCOPE_RE = re.compile(r"^t3code-([a-z0-9]+(?:-[a-z]+)*)-[0-9a-f]{6,}\.scope$")
T3_NON_AGENT_SCOPES = ("terminal", "preview")   # T3's built-in terminals and preview browsers


def which(comm, argv=()):
    """The agent a process is ("claude", "codex", "opencode", "antigravity", "gemini", "aider", "cursor") or None.
    comm: its process name; argv: its first command-line words (argv[0] and, for node/bun, the script)."""
    a = AGENT_COMMS.get(comm or "")
    if a:
        return a
    words = [a.decode(errors="replace") if isinstance(a, bytes) else str(a or "") for a in list(argv)[:8]]
    # argv[0], then the script: node/bun put their own flags first (gemini relaunches as node --max-old-space-size=...)
    for arg in words[:1] + [w for w in words[1:] if not w.startswith("-")][:1]:
        m = ARGV_RE.search(arg)
        if m:
            return AGENT_COMMS.get(m.group(1), m.group(1))
        m = PKG_RE.search(arg)
        if m:
            name = next(g for g in m.groups() if g) if any(m.groups()) else "opencode"
            return AGENT_COMMS.get(name, name)
    return None


def is_agent_comm(comm):
    """Only the process name (cheap: health samples every minute read nothing else)."""
    return (comm or "") in AGENT_COMMS


def label(agent):
    """How people read an agent's name."""
    return {"claude": "Claude", "codex": "Codex", "opencode": "OpenCode", "antigravity": "Antigravity",
            "gemini": "Gemini", "aider": "Aider", "cursor": "Cursor", "acp": "Agent"}.get(agent or "", "Agent")


def t3_scope_provider(unit):
    """The provider of a T3 agent-session scope (claude, codex, acp, ...), or None for anything else, T3's
    terminals and preview browsers included."""
    m = T3_SCOPE_RE.match(unit or "")
    if not m:
        return None
    what = m.group(1)
    if what.split("-")[0] in T3_NON_AGENT_SCOPES or what.startswith("preview"):
        return None
    return what


def read_proc(pid, proc="/proc"):
    """(comm, [argv0, argv1]) of a process, or None if it's gone."""
    try:
        with open(f"{proc}/{pid}/comm") as f:
            comm = f.read().strip()
        with open(f"{proc}/{pid}/cmdline", "rb") as f:
            argv = f.read(4096).split(b"\0")[:2]
    except OSError:
        return None
    return comm, [a.decode(errors="replace") for a in argv]


# ---------- did an agent work on a project lately? (any provider) ----------
# Claude Code keeps a transcript folder per project (~/.claude/projects/<path with - for every non-alnum>), the
# T3 app's Claude sessions included. Codex keeps dated session files whose first line records the working
# directory (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl). Gemini CLI keeps a folder per project named after the
# sha256 of the project's folder (~/.gemini/tmp/<hash>/). Agents with no per-project record (Antigravity,
# OpenCode, the rest) count while a session of theirs runs with its working directory in the project.

CLAUDE_PROJECTS = os.path.join(".claude", "projects")
CODEX_SESSIONS = os.path.join(".codex", "sessions")
GEMINI_TMP = os.path.join(".gemini", "tmp")
HEAD_MAX = 64 << 10


def encode_path(path):
    """How Claude Code names a project's transcript folder: the working directory with every other character
    than letters and digits turned into '-' (/home/a/my_app -> -home-a-my-app)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _newest(d, since, depth=0, max_depth=3):
    newest = 0.0
    try:
        it = os.scandir(d)
    except OSError:
        return 0.0
    with it:
        for e in it:
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    t = _newest(e.path, since, depth + 1, max_depth) if depth < max_depth else 0.0
                else:
                    t = e.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if t > newest:
                newest = t
                if newest >= since:
                    return newest
    return newest


def claude_write(home, keys, since):
    """Newest write to the account's Claude Code transcripts in project folders matching `keys`, stopping early
    at the first one newer than `since`. 0 when none match."""
    newest = 0.0
    try:
        dirs = [e for e in os.scandir(os.path.join(home, CLAUDE_PROJECTS)) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0.0
    for e in dirs:
        if not any(k in e.name for k in keys):
            continue
        newest = max(newest, _newest(e.path, since))
        if newest >= since:
            break
    return newest


CODEX_CWD_RE = re.compile(r'"cwd"\s*:\s*"((?:[^"\\]|\\.){1,4096})"')


def _codex_project(path, uid, cache):
    """Read only the first line. Recheck file identity and ownership on each lookup.
    The bounded tick cache holds encoded directories, never session contents."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid):
            return None
        key = (st.st_uid, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if cache is not None and key in cache:
            return cache[key]
        with os.fdopen(fd, "rb", buffering=4096, closefd=False) as f:
            line = f.readline(HEAD_MAX)
        match = CODEX_CWD_RE.search(line.decode("utf-8", "replace"))
        if not match:
            return None
        project = encode_path(match.group(1).replace("\\/", "/"))
        if cache is not None and len(cache) < 512:
            cache[key] = project
        return project
    except OSError:
        return None
    finally:
        os.close(fd)


def _recent_sessions(home, since):
    base = os.path.join(home, CODEX_SESSIONS)
    for d in _recent_dirs(base, 3):
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_file(follow_symlinks=False) and e.name.endswith(".jsonl"):
                            t = e.stat(follow_symlinks=False).st_mtime
                            if t >= since:
                                yield t, e.path
                    except OSError:
                        continue
        except OSError:
            continue


def codex_write(home, keys, since, uid=None, max_files=200, cache=None):
    """Newest Codex session file written since `since` whose recorded working directory matches `keys`. Only the
    last few days' folders are looked at, newest first."""
    for t, path in heapq.nlargest(max_files, _recent_sessions(home, since)):
        project = _codex_project(path, uid, cache)
        if project is not None and any(k in project for k in keys):
            return t
    return 0.0


def _recent_dirs(base, levels):
    """The newest few leaf folders of a YYYY/MM/DD tree (the last two days of each)."""
    dirs = [base]
    for _ in range(levels):
        nxt = []
        for d in dirs:
            try:
                with os.scandir(d) as it:
                    kids = sorted((e.path for e in it if e.is_dir(follow_symlinks=False)), reverse=True)[:2]
            except OSError:
                continue
            nxt += kids
        dirs = nxt
    return dirs


def gemini_write(home, workdirs, since):
    """Newest write in Gemini CLI's per-project folders for these project folders (named by their sha256)."""
    newest = 0.0
    for wd in workdirs:
        h = hashlib.sha256(wd.rstrip("/").encode()).hexdigest()
        d = os.path.join(home, GEMINI_TMP, h)
        if os.path.isdir(d) and not os.path.islink(d):
            newest = max(newest, _newest(d, since))
    return newest


def live_sessions_in(uids, keys, proc="/proc", skip=("claude", "codex", "gemini")):
    """True if an agent session of `uids` (any agent but those in `skip`, whose own records are read instead) runs
    with its working directory in a project matching `keys`."""
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"{proc}/{pid}").st_uid not in uids:
                continue
        except OSError:
            continue
        p = read_proc(pid, proc)
        if not p:
            continue
        a = which(*p)
        if not a or a in skip:
            continue
        try:
            cwd = encode_path(os.readlink(f"{proc}/{pid}/cwd"))
        except OSError:
            continue
        if any(k in cwd for k in keys):
            return True
    return False


def last_project_activity(home, keys, since, now, uid=None, workdirs=(), proc="/proc", codex_cache=None):
    """Newest sign that any agent of this account worked on a project: Claude transcripts, Codex sessions, Gemini
    project folders, and `now` while another agent's session runs in it. Stops early once one is newer than
    `since`. 0 when nothing matches."""
    newest = claude_write(home, keys, since)
    if newest >= since:
        return newest
    newest = max(newest, codex_write(home, keys, since, uid, cache=codex_cache))
    if newest >= since:
        return newest
    newest = max(newest, gemini_write(home, workdirs, since))
    if newest >= since:
        return newest
    if uid is not None and live_sessions_in({uid}, keys, proc):
        return now
    return newest
