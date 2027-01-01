"""Session placement: a new agent session starts on the machine with room, without the agent choosing.

  box balance [--json] [--log N]     where sessions went lately and why; each machine's room now
  box balance on|off                 for this account (BALANCE=0 in sharedbox.conf: the whole machine)
  box _balance-hook                  PreToolUse hook on T3's thread-starting tools (delegate_task, t3_thread_launch,
                                     create_threads); see place()
  box balance --explain [needs]      which machines can run such a task now, and why the others can't (lib/sbcapable.py)
  box balance --dry-run on|off       also log where each start would have gone by what its task needs
  box _route-check                   the same for one task's needs: project, commit, tool versions (request on stdin)
  box _route-compare                 the dry run's second opinion (background, request on stdin)
  box _route-info                    what another machine needs to know to start a session here (over SSH)
  box _route-refresh                 read _route-info of every machine again (background)
  box _route-prepare NAME            bring a project to machine NAME for the next start (background, request on stdin)

A start leaves this machine only when another one clearly has more room (sbmulti.score/pick: sessions already there,
starts of the last minutes, cores, memory, a person at the machine) and nothing ties the work to this one. What the
hook can do depends on the tool:
  t3_thread_launch   rewritten: environmentId, that machine's projectId, the same model and mode, a worktree at the
                     same commit
  delegate_task      rewritten: target.environmentId + projectId, isolation "worktree". T3 starts a linked delegate's
                     checkout from the origin's branch, so the task text pins the parent's commit (note_for_child)
  create_threads     T3 always uses the caller's own project and checkout for it, whatever the target says: refused once
                     with the t3_thread_launch calls to make instead
A native subagent (Claude's Agent, Codex's spawn_agent) is part of its parent's process: no hook can start it on
another machine. Its heavy commands can still run elsewhere (`heavy`, `box run --anywhere`).

Work that stays here (stay_reason, text_ties, checkout_ties): an environment the caller named; a machine named in the
text (except instructions for reading a file remotely), "this machine", a service on localhost, a file or folder that exists here (also one of the checkout's that the
new session's commit doesn't have); for work in the caller's own checkout also uncommitted changes, a named file Git
ignores, a server running from it, a localhost database in its .env, or a role that edits files. Commits that aren't pushed don't tie it when the other machine can reach this one over SSH: the
new session fetches the exact commit straight from this checkout, and nothing is pushed anywhere. A worktree never gets uncommitted changes, on this machine or another, so those don't tie it.

Asked once: when another machine clearly has more room and this one is nearly full, a start that would stay only because of
how the caller put it (its words, a file here, "shared", this machine's own id) isn't kept here silently. The call is
refused once with the numbers and what to change (ask_text). Each start gets its own question until the caller repeats
the same call. Then it runs here and the session isn't asked again for ASK_EVERY.

What a task needs (lib/sbcapable.py): a task that says so in a treehouse-needs block only goes to a machine that has it. Machines
are filtered by their own answers first and scored after, the chosen one is asked again right before the start, and one that
refuses then is replaced by one other. Every start of such a task is written into a ledger at one place, right before the answer
(reserve, lib/sbstarts.py), as is every call with a request id, and a repeated call first finds out what became of the earlier one.
Without that note such a call is refused, also when time runs out. A call with neither block nor id takes none of these steps.

Never in the way: everything slow runs in parallel under DEADLINE, what other machines say about projects is cached and
refreshed in the background, a machine that didn't answer is skipped for a minute, and any error, timeout or missing
piece starts the session here. If a rewritten start fails, making the same call again runs it here.

Stdlib only. The decisions are pure functions; I/O goes through small functions the tests replace.
"""

import contextlib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

import sbbalance
import sbcapable
import sbpause
import sbprojects
import sbstarts
import sbtell
import sbworkspace

LOG_REL = os.path.join(".sharedbox", "placements.jsonl")       # one line per decision, newest last
STATE_REL = os.path.join(".sharedbox", "route-state.json")     # {"seen", "down", "prepare", "cant", "bad": times by key, "moved":
#                                                                {call: [[machine, tool call]]}, "sent": see count()}
PEERS_REL = os.path.join(".sharedbox", "route-peers.json")     # {machine: its _route-info + "ts", "asked": {machine: when}}
CHECKS_REL = os.path.join(".sharedbox", "route-checks.json")   # {machine:question: its _route-check + "ts"}
DRY_REL = os.path.join(".sharedbox", "balance-dry-run")
OFF_REL = os.path.join(".sharedbox", "balance-off")
LOG_KEEP = 300
DEADLINE = 5.5            # the whole hook, normally under a second. Generous: it's slow when this machine is overloaded,
#                           which is exactly when starting the session elsewhere matters. Codex gives a hook 10 seconds
LEAVE_BY = 6.5            # whatever hangs, also where a signal can't reach: the process ends, and the call runs as it was
PEER_TIMEOUT = 1.5        # one machine's numbers
INFO_WAIT = 2.5           # the first question about its projects, over SSH; later ones come from the cache
INFO_FRESH = 600          # older than this: used, and read again in the background
INFO_MAX = 86400
PROVIDER_MAX = 6 * 3600  # T3 can sleep on an idle worker. Never treat yesterday's model list as current.
CHECK_WAIT = 2.5          # a task's needs, asked over SSH
CHECK_FRESH = 600         # an answer about them older than this is no answer
CHECK_AGAIN = 15          # the chosen machine is asked again right before the start when its answer is older than this
TOOL_WAIT = 1.5           # one program's --version
LINKS_WAIT = 2.5          # T3's links, read for the first time
ASK_LEFT = 2.0            # with less than this many seconds left no machine is asked again
LEDGER_WAIT = 0.5         # for the ledger's lock, when T3 can tell a repeat itself
NOTE_WAIT = 0.1           # what is said about used-up plans; it is looked up while the machine is chosen
PLANS_WAIT = 0.2          # which plans are used up here, for the router
MAX_TRIES = 2             # machines a refused start is tried on: the first, and one other
DOWN_FOR = 60             # a machine that didn't answer isn't asked again for this long
BAD_FOR = 600             # a machine where a start failed gets no new ones for this long
RETRY_WINDOW = 1800       # the same call again within this: the moved one failed, so it runs here
ASK_EVERY = 1800          # after a repeat the session can keep work here without being asked again
NEARLY_FULL = 0.15        # ... and only while less than this share of the cores is free here (or it is struggling)
PREPARE_EVERY = 3600      # bringing a missing project to a machine is tried at most this often
PREPARE_AT_ONCE = 2       # ... on this many machines, the roomiest first
CANT_FOR = 6 * 3600       # a machine that couldn't take a project isn't the one to bring it to for this long
PENDING_FULL, PENDING_GONE = 180, 600   # a start counts as PENDING_CORES for 3 minutes, then fades until 10
WARM_ROOM = 0.5           # installed dependencies are worth staying for while this share of the cores is free
DISK_FREE = 15            # % of a machine's disk: with less, sessions from elsewhere (checkouts, dependencies) don't go there
READ_ROLES = ("research", "review", "test")   # delegates whose result is their answer, not files in the checkout
TOOLS = ("delegate_task", "t3_thread_launch", "create_threads")
WARM_DIRS = ("node_modules", ".venv", "venv", "target", "vendor")
SYSTEM_DIRS = ("/usr", "/etc", "/nix", "/bin", "/sbin", "/lib", "/dev", "/proc", "/sys", "/run/current-system")


class Late(BaseException):
    """Time is up. Not an Exception: code on the way that swallows those must not swallow this."""


# ---------- what ties work to this machine (pure, except file lookups) ----------

HERE_RE = re.compile(r"\b(?:(?:this|the current|the local|the same) (?:machine|computer|box|host|laptop)"
                     r"|(?:run|keep|stay|build|test)(?: [\w-]+){0,5} here"
                     r"|start(?: [\w-]+){1,5} here"
                     r"|(?:don['’]t|do not|never) (?:run|start|move|send|delegate|build|test)"
                     r"(?: [\w-]+){0,5} (?:elsewhere|anywhere else)"
                     r"|(?:don't|do not|never|not) [^.\n]{0,40}\b(?:another|other|different)"
                     r" (?:machines?|computers?|box(?:es)?|hosts?))\b", re.I)
LOCAL = r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])"
PORT_RE = re.compile(rf"(?<![\w.-]){LOCAL}:\d{{2,5}}\b"
                     rf"|\b[a-z][\w+.-]*://(?:[^\s/@]*@)?(?P<endpoint>{LOCAL}(?::\d+)?)(?![\w.-])"
                     rf"|\b(?:on|at|to|from) {LOCAL}(?![\w.-]*\w)", re.I)
PATH_RE = re.compile(r"(?<![\w./~@-])(~/|/)([\w.@+~-][\w.@+~/-]*)")
QUOTED_RE = re.compile(r"([\"'`])(~/|/)([^\"'`\n]* [^\"'`\n]*)\1")     # a path with spaces
WORD_RE = re.compile(r"[\w.@+-][\w.@+/-]*")


def far_paths(names):
    """NAME:/path or NAME:~/path, a file on a machine that is said to be there."""
    return re.compile(r"(?<![\w@./-])(?:[\w.-]+@)?(?:" + "|".join(map(re.escape, names)) + r")(?:\.[\w.-]+)?:(?=~?/)[^\s\"'`)]+", re.I)


def read_far(names):
    """An explicit way to read files over SSH. Match the whole quoted read so redirects and chained commands still tie."""
    host = "(?:" + "|".join(map(re.escape, names)) + ")"
    read = r"(?:cat|head|tail|ls|grep|rg)(?: (?!-)[\w.@+~/-]{1,120}){1,4}`"
    return re.compile(
        rf"\bread(?: first)?,? on (?P<source>{host}) \(elsewhere `ssh (?P=source) {read}\)"
        rf"(?:,? (?:under|in|at) (?:~/|/)[\w.@+~/-]+)?"
        rf"|\b(?:elsewhere|from another (?:machine|computer|host))[:,]? (?:read (?:it |them )?with )?`ssh {host} {read}", re.I)


def unfold(text, home):
    """$HOME and file:// written out, so a path is found however it's spelled."""
    return re.sub(r"\bfile://(?=/)", "", re.sub(r"\$(?:HOME\b|\{HOME\})", lambda _: home, text))


def text_ties(text, names, home, own=(), exists=os.path.lexists):
    """Why the text needs this machine, or "". own: folders whose paths are rewritten for the other machine. A file written
    as NAME:/path or with instructions for reading it remotely can be used elsewhere."""
    if HERE_RE.search(text):
        return "the task is about this machine"
    if m := PORT_RE.search(text):
        # Placement reasons are logged. Only copy the local address from a URL.
        if m["endpoint"]:
            return f"the task uses a service on {m['endpoint']}"
        return f"the task uses {m.group(0)}"
    # A path that rewrite() would make relative to the new checkout would break the remote command.
    text = read_far(names).sub(lambda m: m[0] if localize(m[0], own, home) != m[0] else " ", text)
    text = far_paths(names).sub(" ", text)
    for n in names:
        if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text, re.I):
            return f"the task names {n}"
    text = unfold(text, home)
    for lead, rest in PATH_RE.findall(text) + [m[1:] for m in QUOTED_RE.findall(text)]:
        p = os.path.normpath((home + "/" if lead == "~/" else "/") + rest.rstrip("."))
        if p.count("/") < 2 or p == home or any(p == d or p.startswith(d + "/") for d in SYSTEM_DIRS):
            continue
        if any(p == o or p.startswith(o + "/") for o in own):
            continue
        if exists(p):
            return f"the task uses {p.replace(home, '~', 1)}, which is on this machine"
    return ""


def localize(text, own, home):
    """Paths into the caller's checkout (/home/me/app/x or ~/app/x), as paths in the new one."""
    for o in sorted(own, key=len, reverse=True):
        for form in ("file://" + o, o, *(o.replace(home + "/", h + "/", 1) for h in ("~", "$HOME", "${HOME}"))):
            text = re.sub(r"(?<![\w.~/-])(?<!\w:)" + re.escape(form) + "/", "./", text)
            text = re.sub(r"(?<![\w.~/-])(?<!\w:)" + re.escape(form) + r"(?![\w/-])", "your checkout", text)
    return text


def own_paths(text, own, home):
    """The files the text names inside the caller's checkouts: [(folder, relative path)], "" for the folder itself."""
    out = []
    for lead, rest in PATH_RE.findall(unfold(text, home)):
        p = os.path.normpath((home + "/" if lead == "~/" else "/") + rest.rstrip("."))
        for o in own:
            if p == o or p.startswith(o + "/"):
                out.append((o, p[len(o) + 1:]))
                break
    return out


SHARED = "it edits files in the caller's own checkout"


def stay_reason(tool, inp):
    """Why this call can't or shouldn't start elsewhere, from the call alone. "explicit": the caller chose."""
    if tool == "delegate_task":
        t = inp.get("target") if isinstance(inp.get("target"), dict) else {}
        if t.get("environmentId"):
            return "explicit"
        if inp.get("isolation") != "worktree" and inp.get("role") not in READ_ROLES:
            return SHARED
    elif tool == "t3_thread_launch":
        ws = inp.get("workspaceStrategy") if isinstance(inp.get("workspaceStrategy"), dict) else {}
        if inp.get("environmentId"):
            return "explicit"
        if ws.get("type") == "existing_worktree":
            return "it was given a worktree on this machine"
        if ws.get("type") == "root":
            return "it was given the project's own folder on this machine"
        if ws.get("repositories"):
            return "its project has several repositories"
        if inp.get("attachments"):
            return "its attachments are on this machine"
    elif tool == "create_threads":
        ts = inp.get("threads")
        if not isinstance(ts, list) or not ts or not all(isinstance(t, dict) and t.get("prompt") for t in ts):
            return "its threads start without a task"
        if any((t.get("target") or {}).get("environmentId") for t in ts):
            return "explicit"
    return ""


def call_text(tool, inp):
    if tool == "create_threads":
        return "\n".join(str(t.get("prompt") or "") + "\n" + str(t.get("title") or "") for t in inp["threads"])
    return str(inp.get("title") or "") + "\n" + str(inp.get("task" if tool == "delegate_task" else "message") or "")


ASK_HOW = {
    "words": "leave out what says so (other machines have the same account, tools, rules and sign-ins). "
             "Write paths for inputs and results on this machine as {here}:/path",
    "files": "write files it needs as {here}:/path, so it copies them itself first (rsync over SSH works between the machines)",
    "shared": "give it isolation \"worktree\" and commit what it needs; its answer names the branch to fetch",
    "explicit": "leave out the environment id, or use {env} ({to}) with a projectId from t3_project_list there",
}


def ask_text(here, to, env, why, kind, load, cores, room):
    how = ASK_HOW[kind].format(here=here, to=to, env=env)
    return (f"treehouse: {here} is full (load {load:g} on {cores} cores) and {to} has about {room:g} cores free. This would "
            f"start on {here} because {why}. Does it really need {here}?\n"
            f"- It doesn't: {how}. Then make the call again and it starts where there's room.\n"
            f"- It does (a service, hardware or a lot of data that is only there): make the same call again, it runs here. "
            f"After that you won't be asked again for {ASK_EVERY // 60} minutes.")


def fingerprint(session, tool, inp):
    """The same call by the same session, whatever its request id."""
    d = {k: v for k, v in inp.items() if k != "clientRequestId"}
    return hashlib.sha1(json.dumps([session, tool, d], sort_keys=True).encode()).hexdigest()[:16]


def tool_result(path, call):
    """An earlier tool call's result block from Claude Code's transcript, "running" (no result yet; the calls of one message only
    get there once all their hooks have answered), or None without a transcript (Codex)."""
    if not path or not call:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - (4 << 20)))
            lines = [ln for ln in f.read().split(b"\n") if call.encode() in ln]
    except OSError:
        return None
    for ln in lines:
        try:
            blocks = json.loads(ln)["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        for b in blocks if isinstance(blocks, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") == call:
                return b
    return "running"


def call_result(path, call):
    """What became of an earlier tool call: "failed", "model", "ok", "running", or "" when nothing says."""
    b = tool_result(path, call)
    if not isinstance(b, dict):
        return b or ""
    if not b.get("is_error"):
        return "ok"
    return "model" if re.search(r"\bmodel_unavailable\b", str(b.get("content") or ""), re.I) else "failed"


# ---------- the checkout ----------

def git_facts(root, git=sbprojects.run_git, ref="HEAD"):
    """{"url", "sha", "branch", "tip"} of `ref` in root; branch is a branch of the origin that has the commit ("" when
    it's only on this machine), tip True when it is that branch's newest known commit. None without an origin another
    machine can use: nothing says which project it is there."""
    def out(*a):
        rc, o, _ = git(list(a), cwd=root, timeout=2)
        return o.strip() if rc == 0 else ""
    url = out("config", "--get", "remote.origin.url")
    sha = out("rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if not sbprojects.cloneable(url) or not sha:
        return None
    rows = out("for-each-ref", "--contains", sha, "--format=%(objectname) %(refname:strip=3)",
               "refs/remotes/origin").splitlines()
    refs = [r.split(" ", 1) for r in rows if " " in r and not r.endswith(" HEAD")]
    if not refs:
        return {"url": url, "sha": sha, "branch": "", "tip": False}
    tips = [n for s, n in refs if s == sha]
    pref = [n for n in ("main", "master") if n in tips] or tips or [n for _, n in refs]
    return {"url": url, "sha": sha, "branch": pref[0], "tip": bool(tips)}


def checkout_ties(root, git=sbprojects.run_git, listening=None, services=True):
    """What a session working in this checkout would miss on another machine, or "". services: False when the other one
    can run the project's own (lib/sbworkspace.py)."""
    rc, dirty, _ = git(["status", "--porcelain"], cwd=root, timeout=2)
    if rc != 0 or dirty.strip():
        return "the checkout has uncommitted changes" if rc == 0 else "git status didn't answer"
    if (listening or serves_from)(root):
        return "a server is running from the checkout"
    return local_env(root) if services else ""


def local_env(root):
    """Why work in this folder needs a service of this machine (a database, say), going by its .env files, or ""."""
    for name in (".env", ".env.local", ".env.development", ".env.test"):
        try:
            with open(os.path.join(root, name), errors="replace") as f:
                if re.search(r"(?:localhost|127\.0\.0\.1)", f.read(65536)):
                    return f"its {name} points at a service on this machine"
        except OSError:
            continue
    return ""


def serves_from(root, proc="/proc"):
    """One of this account's processes listens on a port and works in `root`."""
    inodes = set()
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc, "net", name)) as f:
                inodes |= {c[9] for c in (ln.split() for ln in f.read().splitlines()[1:]) if len(c) > 9 and c[3] == "0A"
                           and c[7] == str(os.getuid())}
        except OSError:
            continue
    if not inodes:
        return False
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            cwd = os.readlink(os.path.join(proc, pid, "cwd"))
            if cwd != root and not cwd.startswith(root + "/"):
                continue
            for fd in os.listdir(os.path.join(proc, pid, "fd")):
                ln = os.readlink(os.path.join(proc, pid, "fd", fd))
                if ln.startswith("socket:[") and ln[8:-1] in inodes:
                    return True
        except OSError:
            continue
    return False


# ---------- T3's records on this machine (read-only) ----------

def t3_base(home):
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(home, ".t3"), "userdata")


def env_id(base):
    """The environment id of the T3 with this data folder, or ""."""
    try:
        with open(os.path.join(base, "environment-id")) as f:
            return f.read(100).strip()
    except OSError:
        return ""


def site_env_ids(cfg):
    """The T3 the public site opens for the owner account, when that is another one than `box t3` runs (OWNER_SITE_T3)."""
    site = str(cfg.get("OWNER_SITE_T3") or "").split()
    return {env_id(os.path.join(site[1], ".t3", "userdata"))} - {""} if len(site) == 2 else set()


def t3_rows(home, sql, args=()):
    import sqlite3
    con = sqlite3.connect(f"file:{os.path.join(t3_base(home), 'statev2.sqlite')}?mode=ro", uri=True, timeout=0.5)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def thread_of_session(home, session):
    """The T3 thread an agent's own session id belongs to, or "" (T3 records it for Claude and Codex alike)."""
    rows = t3_rows(home, "SELECT thread_id FROM orchestration_v2_projection_provider_threads WHERE "
                         "json_extract(payload_json, '$.nativeThreadRef.nativeId') = ? LIMIT 1", (session,)) if session else []
    return rows[0][0] or "" if rows else ""


def caller_thread(home, thread_id):
    """The thread that makes the call: {"id", "project", "root", "worktree", "model", "runtime", "interaction"}, or None."""
    if not thread_id:
        return None
    rows = t3_rows(home, "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread_id,))
    d = json.loads(rows[0][0]) if rows else {}
    if not d.get("projectId"):
        return None
    return {"id": thread_id, "project": d["projectId"], "root": project_root(home, d["projectId"]), "worktree": d.get("worktreePath") or "",
            "model": d.get("modelSelection") or {}, "runtime": d.get("runtimeMode") or "",
            "interaction": d.get("interactionMode") or ""}


def project_root(home, project):
    rows = t3_rows(home, "SELECT workspace_root FROM projection_projects WHERE project_id = ? AND deleted_at IS NULL",
                   (project,))
    return rows[0][0] if rows else ""


def scratch_root(root):
    return root.rstrip("/").endswith("/.t3/scratch")


def repositories(home, git=sbprojects.run_git):
    """({project: (rank, T3's id)}, T3's folder for work without a project, {origin that is a folder on some machine: id}). The rank ends with
    the folder; of several folders with one repository the main one counts."""
    projects, scratch, clones = {}, "", {}
    for pid, root in t3_rows(home, "SELECT project_id, workspace_root FROM projection_projects WHERE deleted_at IS NULL "
                                   "AND archived_at IS NULL"):
        if scratch_root(root):
            scratch = pid
            continue
        if not os.path.isdir(root):
            continue
        main = os.path.isdir(os.path.join(root, ".git"))    # a file: a worktree of another checkout
        rc, url, _ = git(["config", "--get", "remote.origin.url"], cwd=root, timeout=5)
        if rc != 0 or not url.strip():
            continue
        if CLONE_RE.fullmatch(url.strip()):
            clones[url.strip()] = pid       # of a folder on some machine: only that one can say which project it is
        rank = (not main, len(root), root)
        key = repo_key(url)
        if key not in projects or rank < projects[key][0]:
            projects[key] = (rank, pid)
    return projects, scratch, clones


def route_info(home, git=sbprojects.run_git, back=""):
    """What another machine asks for before it starts a session here: this account's T3 projects by repository (never
    their contents), stored sign-ins, T3's provider checks, and `back`: how this machine reaches the asking one ("" if it can't). A repository with several folders in T3 answers with its main one."""
    projects, scratch, clones = repositories(home, git)
    import sbcommon as sb
    import sbrouterusage
    cfg = sb.load_config()
    ready = ready_logins(home)
    billing = sbrouterusage.billing_for_peer(home)
    providers = provider_checks(home, ready, billing)
    return {"v": 1, "projects": {k: p for k, (_, p) in projects.items()}, "scratch": scratch, "clones": clones,
            "env": env_id(t3_base(home)), "envs": sorted(site_env_ids(cfg)),
            "ready": ready, "billing": billing, "providers": providers, "paused": exported_pauses(home),
            "router": sbrouterusage.summary_for_peer(home, cfg=cfg),
            "back": back, "workspaces": sbworkspace.ready_info(home)}


def tool_env(home):
    """Where an agent session finds programs. /usr/bin last: on NixOS a name there is whatever the asking program's own PATH has first,
    treehouse's shims (bin/sharedbox-route-shim) included."""
    last = ("/usr/bin", "/bin")
    dirs = [f"{home}/.local/bin", "/usr/local/bin", f"{home}/.nix-profile/bin", f"/etc/profiles/per-user/{os.path.basename(home)}/bin",
            "/run/current-system/sw/bin", f"{home}/go/bin", f"{home}/.cargo/bin", *os.environ.get("PATH", "").split(":")]
    dirs = [d for d in dirs if d and d not in last and "/.claude/" not in d and not d.rstrip("/").endswith("/route-bin")]
    return {**os.environ, "PATH": ":".join([*dict.fromkeys(dirs), *last])}


def program(name, env):
    """The real program, or None: a shim is there also when what it stands for isn't."""
    path = shutil.which(name, path=env["PATH"])
    return path if path and os.path.basename(os.path.realpath(path)) != "sharedbox-route-shim" else None


def printed(argv, env, wait, most=4096):
    """What a program prints within `wait` seconds when it ends well and says no more than `most` bytes, else "". Whatever it started ends
    with it."""
    try:
        p = subprocess.Popen(argv, cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True)
    except OSError:
        return ""
    end, got, done = time.monotonic() + wait, b"", False
    try:
        while len(got) <= most and select.select([p.stdout], [], [], max(0, end - time.monotonic()))[0]:
            more = os.read(p.stdout.fileno(), most + 1 - len(got))
            if not more:
                done = p.wait(max(0.01, end - time.monotonic())) == 0
                break
            got += more
    except (OSError, subprocess.TimeoutExpired):
        done = False
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.stdout.close()
        p.wait()
    return got.decode(errors="replace") if done else ""


def tool_fact(name, version, env):
    """{"installed", "version"} of one program. It only runs when its version matters."""
    path = program(name, env)
    if not path or not version:
        return {"installed": bool(path)}
    args = {"go": ["version"], "java": ["-version"], "ffmpeg": ["-version"], "ffprobe": ["-version"], "tmux": ["-V"], "ssh": ["-V"]}.get(name, ["--version"])
    return {"installed": True, "version": sbcapable.read_version(name, printed([path, *args], env, TOOL_WAIT))}


def has_commit(root, commit, git=sbprojects.run_git):
    """True, False, or None when git didn't say. Never downloads it: a clone without old files would."""
    rc = git(["--no-lazy-fetch", "cat-file", "-e", commit + "^{commit}"], cwd=root, timeout=2)[0]
    return True if rc == 0 else False if rc in (1, 128) else None


def started_here(home, start):
    """The T3 thread whose first message has this start id, "" when none has, None when T3's records can't be read."""
    since = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(time.time() - sbstarts.KEEP - 3600))
    try:
        rows = t3_rows(home, "SELECT thread_id FROM orchestration_v2_projection_messages WHERE role = 'user' AND created_at > ? "
                             "AND instr(payload_json, ?) > 0 ORDER BY created_at LIMIT 1", (since, sbstarts.note(start).strip()))
    except Exception:  # noqa: BLE001 - another T3 version, a locked or missing database: nothing known
        return None
    return str(rows[0][0]) if rows else ""


def paused_there(info, sid, model, now):
    """When a used-up plan of another machine is worth another look, or 0. Its report may be odd: then nothing is known."""
    try:
        return float((sbpause.paused_in(info.get("paused"), sid, model, now) or {}).get("until") or 0)
    except (KeyError, TypeError, ValueError, AttributeError):
        return 0


def exported_pauses(home):
    try:
        return sbpause.export(home)
    except Exception:  # noqa: BLE001 - an odd T3 database must not cost this machine its whole answer
        return []


def sign_in_facts(home, q, now):
    """{sign-in: what sbcapable.clean_sign_in takes} for the sign-ins the question is about. Numbers, yes and no: no label, no
    name of another model, no reason."""
    import sbcommon as sb
    import sbrouter
    import sbrouterusage
    ready = {sid: d for sid, d in ready_logins(home).items() if d == q["agent"] or sid == q["sign_in"]}
    if not ready:
        return {}
    instances = sbrouterusage.provider_instances(home)
    billing = {sid: info["billing"] for sid, info in instances.items()}
    seen = provider_checks(home, ready, billing)
    state, plans = sbrouterusage.read_state(home), sbrouterusage.summary_for_peer(home, cfg=sb.load_config(), now=now)
    rows, worked, out = exported_pauses(home), sbpause.read_state(home).get("worked") or {}, {}
    for sid, driver in ready.items():
        wish = (state.get("prefs") or {}).get(sid) or ((state.get("subs") or {}).get(sid) or {}).get("preference") or "normal"
        x = out[sid] = {"driver": driver, "billing": billing.get(sid) or "unknown", "never": wish == "never", "allowance": sbpause.allowance(home, sid, instances),
                        "worked": float((worked.get(sid) or {}).get(q["model"].lower()) or 0)}
        if sid in seen:
            c = seen[sid]
            x["seen"] = {"at": c["at"], "ok": c["ok"], "offers": q["model"] in c["models"] if q["model"] else None}
        stops = [r for r in rows if sbpause.paused_in([r], sid, q["model"], now)]
        if stops:
            x["paused"] = {"until": max(r["until"] for r in stops), "at": max(r["at"] for r in stops), "all": any(r["scope"] == "account" for r in stops)}
        if sid in plans:
            p = plans[sid]
            refused, _, until = sbrouter.refusal_state(p, now, q["model"])
            x["plan"] = {k: p[k] for k in ("agents", "burn", "plan_units", "recent_starts")}
            x["plan"].update(windows=[{k: v for k, v in win.items() if k in ("kind", "left", "resets_at", "read_at", "size")}
                                      for win in p["windows"] if isinstance(win, dict)][:8],
                             preference=wish, refused="" if refused == "ok" else refused, until=until)
    return out


def check_report(home, q):
    """This machine's answer to one question (sbcapable.clean_question), and nothing it didn't ask: the one project, the programs it names,
    the sign-ins that could do it. No paths, no names of anything else."""
    if q["start"]:
        return {"v": 1, "started": started_here(home, q["start"])}
    env, tools, now = tool_env(home), {}, time.time()
    ts = [threading.Thread(target=lambda t=t: tools.update({t["name"]: tool_fact(t["name"], t["version"], env)}), daemon=True)
          for t in q["tools"]]
    for t in ts:
        t.start()
    out = {"v": 1, "env": env_id(t3_base(home)), "project": "", "scratch": "", "commit": None, "recipe": ""}
    try:
        projects, scratch, _ = repositories(home) if q["project"] or q["scratch"] else ({}, "", {})
    except Exception:  # noqa: BLE001 - no T3 for this account: a command can still run here
        projects, scratch = {}, ""
    out["scratch"] = scratch if q["scratch"] else ""
    if q["project"] in projects:
        rank, out["project"] = projects[q["project"]]
        out["commit"] = has_commit(rank[2], q["commit"]) if q["commit"] else None
        out["recipe"] = str((sbworkspace.ready_info(home).get(q["project"]) or {}).get("recipe") or "")
    signs = out["sign_ins"] = sign_in_facts(home, q, now)
    out["programs"] = {d: bool(program(p, env)) or any((x.get("seen") or {}).get("ok") and now - x["seen"]["at"] < PROVIDER_MAX
                                                       for x in signs.values() if x["driver"] == d)
                       for d, (p, _) in sbcapable.PROGRAMS.items() if d in {q["agent"], *(x["driver"] for x in signs.values())}}
    for t in ts:
        t.join(TOOL_WAIT + 0.5)
    return {**out, "tools": dict(tools)}


def repo_key(url):
    return sbprojects.norm_url(url).lower()


CLONE_RE = re.compile(r"(?:ssh://)?(?:[\w.-]+@)?([\w.-]+)(?::\d+(?=/)|:)?(/[^/\s]\S*)")     # never https: may hold a token


def clone_of(url, mine):
    """The folder on this machine that `url`, another machine's origin, names ("" when it isn't one). mine: this
    machine's name and address."""
    m = CLONE_RE.fullmatch(url)
    if not m or not {m.group(1), m.group(1).split(".")[0]} & (set(mine) - {None, ""}):
        return ""
    return os.path.normpath(m.group(2))


def _instance_home(v, env_key):
    """Custom profile folder for a T3 provider instance (homePath or an explicit env var), or ""."""
    hp = str(v.get("homePath") or "").strip()
    if hp:
        return os.path.expanduser(hp)
    for e in v.get("environment") or []:
        if isinstance(e, dict) and e.get("name") == env_key and str(e.get("value") or "").strip():
            return os.path.expanduser(str(e["value"]).strip())
    return ""


def _saved_file(path, dead):
    """A sign-in file that isn't known to be refused: {file: the version of it that was} (lib/sbboxagents.py, SIGNED_OUT)."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    return st.st_size > 0 and dead.get(path) != f"{st.st_mtime_ns}:{st.st_size}"


def _nonempty_file(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def provider_checks(home, ready, billing):
    """Read T3's account-local checks without starting T3 or contacting a provider. Export only the decision,
    check time and model identifiers. A reported paid sign-in overrides an apparently flat-rate one on disk."""
    checks = {}
    for sid, driver in ready.items():
        if not sid or os.path.basename(sid) != sid or "\0" in sid:
            continue
        try:
            with open(os.path.join(os.path.dirname(t3_base(home)), "caches", sid + ".json")) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or d.get("instanceId", sid) != sid or d.get("driver", driver) != driver:
            continue
        auth = d.get("auth") if isinstance(d.get("auth"), dict) else {}
        if str(auth.get("type")).lower() in ("apikey", "api_key", "bedrock", "vertex", "foundry"):
            billing[sid] = "api_key"
        models = set()
        for m in d["models"] if isinstance(d.get("models"), list) else []:
            if isinstance(m, dict):
                aliases = m.get("aliases") if isinstance(m.get("aliases"), list) else []
                models.update(v for v in [m.get("slug"), *aliases]
                              if isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/+-]{0,127}", v))
        checks[sid] = {"at": sbbalance.iso_time(d.get("checkedAt")),
                       "ok": d.get("status") == "ready" and auth.get("status") == "authenticated"
                       and d.get("installed") is not False and d.get("enabled") is not False,
                       "models": sorted(models)}
    return checks


def provider_reason(info, sid, model, now, explicit=False):
    """Why this account on one worker can't take the model. Never return an account name or provider message."""
    import sbrouter
    driver = (info.get("ready") or {}).get(sid)
    if not driver:
        return "no saved sign-in"
    if not sbrouter.serves(driver, model):
        return "another provider is needed"
    if paused_there(info, sid, model, now):
        return "the plan or model is used up"
    sub = (info.get("router") or {}).get(sid) or {}
    if sub and sbrouter.evaluate(sub, now, model, allow_api_billing=True, allow_unverified_billing=True)["state"] not in ("ok", "unknown"):
        return "the plan or model is unavailable"
    if "providers" not in info and not explicit:
        return ""  # during upgrades an old peer can still take an inherited session
    check = (info.get("providers") or {}).get(sid) or {}
    at = check.get("at")
    if type(at) not in (int, float) or not at or not -60 <= now - at < PROVIDER_MAX:
        return "no recent sign-in check"
    if check.get("ok") is not True:
        return "T3 couldn't confirm the sign-in"
    if model and (not isinstance(check.get("models"), list) or model not in check["models"]):
        return "T3 didn't list the requested model"
    return ""


def ready_logins(home, env=None):
    """T3 provider instances with stored credentials here: {instance id: driver}. Reads which settings are filled in,
    never sends or prints a value. Respects each instance's own profile folder (homePath / CLAUDE_CONFIG_DIR /
    CODEX_HOME) so a second sign-in of the same company is checked in its own folder, not the default one."""
    env = os.environ if env is None else env
    try:
        with open(os.path.join(t3_base(home), "settings.json")) as f:
            inst = json.load(f).get("providerInstances") or {}
    except (OSError, ValueError):
        inst = {}
    inst = {"claudeAgent": {"driver": "claudeAgent"}, "codex": {"driver": "codex"}, **inst}
    # driver -> (default relative files, profile filename when homePath is set, home env var, auth env keys)
    specs = {
        "claudeAgent": ((".claude/.credentials.json", ".config/treehouse/claude-token"),
                        ".credentials.json", "CLAUDE_CONFIG_DIR",
                        ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")),
        "codex": ((".codex/auth.json",), "auth.json", "CODEX_HOME", ("OPENAI_API_KEY", "CODEX_API_KEY")),
        "antigravity": ((".gemini/antigravity-cli/antigravity-oauth-token",),
                        "antigravity-oauth-token", "ANTIGRAVITY_HOME", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    }
    try:
        with open(os.path.join(home, ".sharedbox", "signed-out.json")) as f:
            dead = json.load(f)
    except (OSError, ValueError):
        dead = {}
    dead = dead if isinstance(dead, dict) else {}
    out = {}
    for name, v in inst.items():
        if not isinstance(v, dict) or v.get("enabled") is False or v.get("driver") not in specs:
            continue
        rels, custom_file, home_var, keys = specs[v["driver"]]
        own = {e.get("name") for e in v.get("environment") or [] if isinstance(e, dict) and e.get("value") != ""}
        if own & set(keys):
            out[name] = v["driver"]
            continue
        custom = _instance_home(v, home_var)
        if custom:
            if _nonempty_file(os.path.join(custom, custom_file)) or (
                    v["driver"] == "antigravity" and _nonempty_file(os.path.join(custom, "antigravity-cli", custom_file))):
                out[name] = v["driver"]
            continue
        if any(env.get(k) for k in keys) or any(_saved_file(os.path.join(home, x), dead) for x in rels):
            out[name] = v["driver"]
    return out


# ---------- the choice (pure) ----------

def pending(sent, now):
    """{machine: starts of the last minutes, fading}: load and session counts lag behind. sent: [{"ts", "to", "n"}]."""
    out = {}
    for e in sent:
        age = now - e.get("ts", 0)      # a little below 0: a hook that began after this one and decided before it
        if not -60 < age < PENDING_GONE or not e.get("to"):
            continue
        w = 1.0 if age < PENDING_FULL else (PENDING_GONE - age) / (PENDING_GONE - PENDING_FULL)
        out[e["to"]] = out.get(e["to"], 0) + w * e.get("n", 1)
    return out


def rooms(rows, speeds, sent, cores, here="", now=None):
    """Each machine's room with the recent starts counted: {name: room}."""
    import sbmulti
    source = next((r["data"] for r in rows if r["name"] == here or r.get("here")), {})
    blocked = sbmulti.link_reason(source or {}, now=now)
    out = {}
    for r in rows:
        name = r["name"]
        local = name == here or r.get("here", False)
        out[name] = 0.0 if blocked and not local else sbmulti.score(
            r["data"], speeds.get(name, 1.0), sent.get(name, 0) * cores, local=local, now=now)
    return out


def choose(here, room, usable, struggling=False, warm=False, cores=0):
    """The machine to start on. usable: the machines that could run it. struggling: this one is past its limits
    (lib/sbbalance.py), so any machine with room will do. warm: the work would leave installed dependencies behind."""
    import sbmulti
    mine = 0.0 if struggling else room.get(here, 0.0)
    if warm and cores and mine >= cores * WARM_ROOM:
        return here
    return sbmulti.pick([{"name": n, "score": mine if n == here else room.get(n, 0.0), "ok": n == here or n in usable}
                         for n in room], here)


# ---------- the rewritten call (pure) ----------

def pin_text(sha, source="origin"):
    """How a session gets to commit `sha`. A check first (its new checkout is usually there already), and a command that
    can't discard anything: agents rightly refuse a `git reset --hard` they can't trace to the person."""
    why = "" if source == "origin" else " It isn't pushed, so it comes from the checkout of the session that started you."
    return (f"The task is about commit {sha}. If `git rev-parse HEAD` shows another one, run "
            f"`git fetch -q {source} && git switch -q --detach {sha}` first; if that fails, stop and say so.{why}")


def copy_note(here):
    return f"For an input at {here}:/path, copy it first (rsync -a). Copy results back only to a destination the task names."


def note_for_child(here, to, sha, dest, source="origin", far=False):
    pin = pin_text(sha, source) + " " if sha else ""
    pin += copy_note(here) + " " if far else ""
    return (f"\n\nYou are on {to}, already in a new checkout of your own: the folder you started in (don't make another one). "
            f"The session that started you works on {here}. {pin}"
            f"That session can't see files here, so put everything it needs in your final answer. If you commit, do it on a "
            f"branch, don't merge, and end with the branch and the folder, so it can run "
            f"`git fetch {dest}:<folder> <branch>`.")


def choose_subscription(tool, inp, th, router_state, ready_map, now, sub_sent=None, require_ready=False):
    """Choose a subscription (provider instance id) when the router is enabled.

    Never changes a model explicitly named by the caller: if a model is named, resolves that model's required driver
    from share/models.json (never the calling thread's driver!) and only switches among ready instances of that driver.
    Never overrides an explicitly chosen provider instance. Never picks pay-per-token API keys or unverified billing.
    Returns (sub_id, why) or ("", "").
    """
    import sbrouter
    if tool not in ("delegate_task", "t3_thread_launch") or not isinstance(router_state, dict):
        return "", ""
    subs_map = router_state.get("subs") or {}
    if len(subs_map) < 2:
        return "", ""
    if require_ready and not ready_map:
        return "", ""
    launch = tool == "t3_thread_launch"
    if launch:
        ms = inp.get("modelSelection") if isinstance(inp.get("modelSelection"), dict) else {}
        explicit_inst = ms.get("instanceId")
        named_model = ms.get("model") or ""
    else:
        tg = inp.get("target") if isinstance(inp.get("target"), dict) else {}
        explicit_inst = tg.get("providerInstanceId")
        named_model = tg.get("model") or ""
    if explicit_inst:
        return "", ""
    req_driver = ""
    if named_model:
        info = sbrouter.model_info(named_model, sbrouter.load_model_table())
        if not info or not info.get("provider"):
            return "", ""  # unknown named model: do not guess driver
        req_driver = str(info["provider"])
    else:
        # Without an explicit model, stay on the parent thread's driver so inherited model slugs stay valid.
        cur_inst = str(((th or {}).get("model") or {}).get("instanceId") or "")
        req_driver = (ready_map or {}).get(cur_inst) or (subs_map.get(cur_inst) or {}).get("driver") or ""
    model = named_model or ((th or {}).get("model") or {}).get("model") or ""
    eligible = []
    for sid, s in subs_map.items():
        if not isinstance(s, dict) or s.get("id") != sid:
            continue
        if ready_map is not None and (require_ready or ready_map) and sid not in ready_map:
            continue
        if req_driver and s.get("driver") != req_driver:
            continue
        eligible.append(s)
    if len(eligible) < 2:
        return "", ""
    starts_by = {}
    for sid, s in subs_map.items():
        combined = list((router_state.get("starts") or {}).get(sid) or ()) + list((sub_sent or {}).get(sid) or ())
        counted_before = float((s or {}).get("agents_at") or 0.0) if isinstance(s, dict) else 0.0
        starts_by[sid] = sbrouter.recent_starts_weight(combined, now, counted_before=counted_before)
    pick = sbrouter.choose(eligible, now, model=model, starts_by_sub=starts_by,
                           allow_api_billing=False, allow_unverified_billing=False)
    if not pick:
        return "", ""
    return pick["id"], pick["why"]


def rewrite_subscription(tool, inp, sub_id, th=None):
    """Return a copy of `inp` with only its provider instance pointed at `sub_id` (keeping any named model)."""
    out = json.loads(json.dumps(inp))
    if tool == "delegate_task":
        out["target"] = {**(out.get("target") or {}), "providerInstanceId": sub_id}
        return out
    ms = dict(out.get("modelSelection") or (th or {}).get("model") or {})
    ms["instanceId"] = sub_id
    out["modelSelection"] = ms
    return out


def count_sub(state, sub_id, now, n=1, on=""):
    """Record a recent subscription start under the same state lock so bursts spread. on: the machine, where that matters."""
    import sbrouter
    subs = state.setdefault("sub_sent", {})
    kept = [e for e in subs.get(sub_id) or [] if -60 < now - e.get("ts", 0) < sbrouter.START_GONE_S]
    kept.append({"ts": now, "n": n, **({"on": on} if on else {})})
    subs[sub_id] = kept[-50:]


def rewrite(tool, inp, plan):
    """The call as it runs on plan["to"]. plan: to, here, env, project, sha ("" when the base is already exact) and source
    (what `git fetch` gets it from), base (a branch of the origin), dest (how that machine reaches this work back), own, thread, scratch."""
    out = json.loads(json.dumps(inp))
    services = plan.get("services") or ""
    far = any(pattern([plan["here"]]).search(call_text(tool, inp)) for pattern in (far_paths, read_far))
    note = note_for_child(plan["here"], plan["to"], plan["sha"], plan["dest"], plan["source"], far) + services
    if tool == "delegate_task":
        out["task"] = localize(out["task"], plan["own"], plan["home"]) + note
        out["target"] = {**(out.get("target") or {}), "environmentId": plan["env"], "projectId": plan["project"]}
        if plan["scratch"]:
            out.pop("isolation", None)
        else:
            out["isolation"] = "worktree"
        return out
    out["environmentId"] = plan["env"]
    th = plan["thread"] or {}
    model = dict(th.get("model") or {})
    if isinstance(model.get("options"), list):    # T3 keeps [{"id", "value"}] and takes {id: value}
        model["options"] = {o["id"]: o["value"] for o in model["options"] if isinstance(o, dict) and "id" in o and "value" in o}
    out.setdefault("modelSelection", model)
    if th.get("runtime"):
        out.setdefault("runtimeMode", th["runtime"])
    if th.get("interaction") in ("default", "plan"):
        out.setdefault("interactionMode", th["interaction"])
    if out.get("message"):
        tip = "\n\n" + copy_note(plan["here"]) if far else ""
        out["message"] = localize(out["message"], plan["own"], plan["home"]) + (note if plan["sha"] else tip + services)
    if plan["scratch"]:
        return out
    out["projectId"] = plan["project"]
    ws = {k: v for k, v in (out.get("workspaceStrategy") or {}).items() if k != "baseRef"}
    out["workspaceStrategy"] = {**ws, "type": "worktree", "startFromOrigin": True}
    if plan["base"]:   # "" when the caller left the base to T3: it takes the origin's default branch there too
        out["workspaceStrategy"]["baseRef"] = "origin/" + plan["base"]
    return out


def launches_instead(inp, plan):
    """The refusal for create_threads: the exact t3_thread_launch calls that do the same on the other machine."""
    calls = []
    for i, t in enumerate(inp["threads"], 1):
        one = {"title": t.get("title") or f"Thread {i}", "message": f"<prompt {i}, unchanged>"}
        tg = t.get("target") or {}
        if tg.get("providerInstanceId") and tg.get("model"):
            one["modelSelection"] = {"instanceId": tg["providerInstanceId"], "model": tg["model"]}
        if t.get("runtimeMode") not in (None, "inherit"):
            one["runtimeMode"] = t["runtimeMode"]
        full = rewrite("t3_thread_launch", one, {**plan, "sha": ""})
        calls.append(json.dumps(full))
    pin = f" Add to each message: \"{pin_text(plan['sha'], plan['source'])}\"" if plan["sha"] else ""
    return (f"{plan['to']} has more room than {plan['here']}, and create_threads can only start threads here. Start them "
            f"there instead: make these t3_thread_launch calls together, with your prompts as the messages.{pin}\n"
            + "\n".join(calls) + "\nIf they have to run here, make the same create_threads call again.")


def told(plan, tool, needs=False):
    """One line for the calling agent about a moved start."""
    s = (f"treehouse started this on {plan['to']} ({plan['why']}). Follow it with the ids in the result, as usual. "
         f"If the call failed, make the same call again: it runs here. Only work that needs this machine: say \"on this machine\" "
         f"in the task.")
    if needs:
        s = (f"treehouse started this on {plan['to']}, which has what it needs ({plan['why']}). Follow it with the ids in the result, as "
             f"usual. If the call failed, make the same call again: treehouse first finds out if it started after all.")
    if tool == "delegate_task":
        s += " Its files are there: its answer names the branch and folder to `git fetch` from."
    return s


# ---------- the hook ----------

def later(fn, default):
    """fn() on the side: a function that gives its result, or `default` when it isn't there after so many seconds more."""
    got = []

    def run():
        with contextlib.suppress(Exception):
            got.append(fn())
    t = threading.Thread(target=run, daemon=True)
    t.start()

    def take(wait):
        t.join(max(0, wait))
        return got[0] if got else default
    return take


def with_state(home):
    return sbbalance.locked_store(os.path.join(home, STATE_REL))


def recent(state, kind, key, now, window):
    t = (state.get(kind) or {}).get(key)
    return isinstance(t, (int, float)) and 0 <= now - t < window


def stamp(state, kind, key, now):
    d = state.setdefault(kind, {})
    for k in [k for k, t in d.items() if not isinstance(t, (int, float)) or not 0 <= now - t < 86400]:
        del d[k]
    d[key] = now


def count(state, to, now, n=1):
    """A start on `to`, for the next decisions (state["sent"]). Under the same lock as the decision itself, so that
    starts at the same moment see each other and spread."""
    state["sent"] = [e for e in state.get("sent") or [] if -60 < now - e.get("ts", 0) < PENDING_GONE]
    state["sent"].append({"ts": now, "to": to, "n": n})


def sent(home):
    try:
        with open(os.path.join(home, STATE_REL)) as f:
            return json.load(f).get("sent") or []
    except (OSError, ValueError, AttributeError):
        return []


def without_urls(text):
    """Keep credentials, query strings and fragments out of placement history."""
    return re.sub(r"\b[a-z][\w+.-]*://\S*", "[URL]", text, flags=re.I)


def log_title(inp):
    return without_urls(str(inp.get("title") or ""))[:80]


def log_entry(entry):
    # Also cover reasons from older releases when displaying or rotating the log.
    return {k: without_urls(v) if k in ("title", "why") and isinstance(v, str) else v for k, v in entry.items()}


def read_log(home, n=LOG_KEEP):
    try:
        with open(os.path.join(home, LOG_REL)) as f:
            lines = f.read().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if isinstance(e, dict) and isinstance(e.get("ts"), (int, float)):
            out.append(log_entry(e))
    return out


def write_log(home, entry):
    path = os.path.join(home, LOG_REL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
        f.write(json.dumps(log_entry(entry)) + "\n")
    if os.path.getsize(path) > 400 * LOG_KEEP * 2:
        keep = read_log(home)
        tmp = f"{path}.tmp-{os.getpid()}"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write("".join(json.dumps(e) + "\n" for e in keep))
        os.replace(tmp, path)


def is_on(cfg, home):
    return sbbalance.enabled(cfg) and not os.path.exists(os.path.join(home, OFF_REL))


def sbmulti_opts():
    import sbmulti
    return sbmulti.SSH_OPTS


class World:
    """The I/O the decision needs, one method each, so the tests can replace them."""

    work = None           # what the ledger calls this start, when it has to be reserved there
    name = start = ""     # this machine's name; the id of the reserved start

    def __init__(self, sb, cfg, user, home):
        self.sb, self.cfg, self.user, self.home = sb, cfg, user, home
        self.boxes = sb.boxes(cfg)

    def here(self):
        import sbmulti
        if not self.name:
            self.name = sbmulti.self_name_of(self.sb, self.boxes)
        return self.name

    def thread(self, session):
        """By session id first: a Codex server that runs several threads has only one environment."""
        return caller_thread(self.home, thread_of_session(self.home, session) or os.environ.get("T3CODE_THREAD_ID"))

    def project_root(self, pid):
        return project_root(self.home, pid)

    def numbers(self, here, skip):
        """[{"name", "data"}] for this machine and every other that answers in time."""
        import sbmulti
        port, found = self.cfg.get("WEB_PORT", "8090"), {}

        def ask(name, ip):
            found[name] = sbmulti.fetch_box(ip, port, PEER_TIMEOUT)[0]
        ts = [threading.Thread(target=ask, args=(n, ip), daemon=True) for n, ip in self.boxes.items()
              if n != here and n not in skip]
        for t in ts:
            t.start()
        rows = [{"name": here, "here": True, "data": sbmulti.local_summary(self.sb, here, self.cfg)}]
        end = time.monotonic() + PEER_TIMEOUT + 0.3
        for t in ts:
            t.join(max(0, end - time.monotonic()))
        return rows + [{"name": n, "data": found.get(n)} for n in self.boxes if n != here and n not in skip]

    def struggling(self):
        return sbbalance.sample(self.sb, self.cfg, self.home)[0]["struggling"]

    def speeds(self):
        import sbmulti
        return sbmulti.speeds(self.cfg)

    def envs(self, wait=True):
        """{machine: T3 environmentId} for links that work and let a session run with full access. The list from the
        last day will do (the machine itself answers for being up, and a link that has gone only costs one retry); it's
        read again in the background, because that takes seconds. wait=False: only what is known already."""
        now = time.time()
        c = self.sb.read_json(os.path.join(self.home, sbbalance.ENVS_REL), {}) or {}
        envs, age = c.get("envs"), now - float(c.get("ts") or 0)
        if not isinstance(envs, list) or not 0 <= age < INFO_MAX:
            envs = sbbalance.t3_envs(self.sb, self.home, now)[0] if wait else []
        elif age > sbbalance.ENVS_TTL or age > 60 and any(
                isinstance(e, dict) and e.get("status") not in (None, "reachable") for e in envs):
            self.background("_route-refresh")
        ok = [e for e in envs if isinstance(e, dict) and e.get("access") in (None, "full-access")
              and not 0 < sbbalance.iso_time(e.get("expiresAt")) < now]
        return sbbalance.env_map(ok, self.boxes, self.claims())

    def here_ids(self):
        """The environment ids of this account's T3s on this machine: the one this runs in, the one `box t3` runs (in the
        account's own home; a second T3 can have another), and the one the public site opens."""
        import pwd
        homes = {self.home, pwd.getpwuid(os.getuid()).pw_dir}
        return {env_id(t3_base(self.home)), *(env_id(os.path.join(h, ".t3", "userdata")) for h in homes),
                *site_env_ids(self.cfg)} - {""}

    def claims(self):
        """{environmentId: (machine, whether new sessions go to it)}, as each machine said itself. An address can lead to
        a T3 that runs elsewhere (one that moved), so what a machine says about its own beats the address."""
        out, me = {}, self.here()
        for n, i in (self.sb.read_json(os.path.join(self.home, PEERS_REL), {}) or {}).items():
            if isinstance(i, dict) and n in self.boxes and n != me:
                out.update({x: (n, False) for x in i.get("envs") or [] if x})
                if i.get("env"):
                    out[i["env"]] = (n, True)
        return {**out, **{x: (me, True) for x in self.here_ids()}}

    def infos(self, names, wait=True):
        """{machine: its _route-info}: the cache, or asked now (in parallel, INFO_WAIT) for a machine that never answered.
        One that was asked in the last DOWN_FOR seconds isn't waited for again: the background read has longer."""
        cache = self.sb.read_json(os.path.join(self.home, PEERS_REL), {}) or {}
        now = time.time()
        out = {n: cache[n] for n in names if isinstance(cache.get(n), dict) and 0 <= now - cache[n].get("ts", 0) < INFO_MAX}
        missing, asked = [n for n in names if n not in out], cache.get("asked") or {}
        ask = [n for n in missing if not 0 <= now - asked.get(n, 0) < DOWN_FOR]
        if ask and wait:
            sbbalance.locked_store(os.path.join(self.home, PEERS_REL))(
                lambda c: c.setdefault("asked", {}).update({n: now for n in ask}))
            out.update(self.refresh(ask, INFO_WAIT))
        if any(n not in out for n in missing) or any(now - v.get("ts", 0) > INFO_FRESH for v in out.values()):
            self.background("_route-refresh")
        return out

    def refresh(self, names, wait):
        import sbmulti
        got, me = {}, shlex.quote(self.here())

        def ask(n):
            dest = sbmulti.ssh_dest(n, self.boxes[n], self.user, self.home)
            try:
                r = subprocess.run(["ssh", *sbmulti.SSH_OPTS, "-o", "ConnectTimeout=3", dest,
                                    sbworkspace.BOX + " _route-info " + me],
                                   capture_output=True, text=True, timeout=wait, stdin=subprocess.DEVNULL)
                d = json.loads(r.stdout) if r.returncode == 0 else None
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return
            if isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("projects"), dict):
                got[n] = {**sbcapable.clean_info(d), "ts": time.time()}
        ts = [threading.Thread(target=ask, args=(n,), daemon=True) for n in names if n in self.boxes]
        for t in ts:
            t.start()
        for t in ts:
            t.join(wait + 0.2)
        got = dict(got)
        if got:
            sbbalance.locked_store(os.path.join(self.home, PEERS_REL))(lambda c: c.update(got))
        return got

    def dry_run(self):
        return os.path.exists(os.path.join(self.home, DRY_REL))

    def left(self):
        """Seconds until the hook has to answer; plenty outside of it."""
        return self.until - time.monotonic() if getattr(self, "until", None) else 60.0

    def later(self, fn, default):
        return later(fn, default)

    def ledger(self):
        return sbstarts.Ledger(self.home)

    def logins(self):
        return ready_logins(self.home)

    def _ask(self, name, req, wait):
        """What `box _route-check` on machine `name` answers, or None. An older treehouse there doesn't know it."""
        try:
            r = subprocess.run(["ssh", *sbmulti_opts(), "-o", "ConnectTimeout=2", self.dest(name), sbworkspace.BOX + " _route-check"],
                               input=json.dumps(req), capture_output=True, text=True, timeout=max(0.1, wait))
            return json.loads(r.stdout) if r.returncode == 0 and len(r.stdout) < 100_000 else None
        except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
            return None

    def paused(self, instance, model, now):
        return sbpause.paused(self.home, instance, model, now)

    def start_note(self, thread, instance, model, now):
        return sbpause.start_note(self.home, thread, instance, model, now)

    def check(self, names, q, wait=CHECK_WAIT):
        """{machine: what it answers to this question}, asked now and all at once. Not checked yet: sbcapable.clean_answer."""
        here = self.here()

        def ask(n):
            return json.loads(json.dumps(check_report(self.home, {**q, "start": ""}))) if n == here else self._ask(n, q, wait)
        takes, end = {n: later(lambda n=n: ask(n), None) for n in names}, time.monotonic() + wait + 0.2
        return {n: take(end - time.monotonic()) for n, take in takes.items()}

    def answers(self):
        return self.sb.read_json(os.path.join(self.home, CHECKS_REL), {}) or {}

    def keep_answers(self, new, now):
        def keep(c):
            for k in [k for k, v in c.items() if not isinstance(v, dict) or not isinstance(v.get("ts"), (int, float))
                      or not 0 <= now - v["ts"] < CHECK_FRESH]:
                del c[k]
            c.update(new)
        sbbalance.locked_store(os.path.join(self.home, CHECKS_REL))(keep)

    def started(self, name, start):
        """The thread that start id `start` became on machine `name`: its id, "" for none, None when that can't be found out."""
        wait = min(CHECK_WAIT, self.left() - 1)
        if name not in self.boxes and name != self.here() or wait < 0.2:
            return None
        got = self.later(lambda: started_here(self.home, start) if name == self.here() else
                         (self._ask(name, {"v": 1, "start": start}, wait) or {}).get("started"), None)(wait + 0.1)
        return got if got == "" and isinstance(got, str) else sbcapable.word(got) or None

    def background(self, *args, stdin=None):
        """`box ARGS` on its own, after the hook has answered."""
        p = subprocess.Popen(["nice", "-n", "10", sbworkspace.BOX, *args], start_new_session=True,
                             stdin=subprocess.PIPE if stdin else subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        if stdin:
            p.stdin.write(stdin.encode())
            p.stdin.close()

    def dest(self, name):
        import sbmulti
        return sbmulti.ssh_dest(name, self.boxes[name], self.user, self.home)

    def git_facts(self, root, ref="HEAD"):
        return git_facts(root, ref=ref)

    def checkout_ties(self, root, services=True):
        return checkout_ties(root, services=services)

    def workspace(self, tree, root):
        """What the project's services need (lib/sbworkspace.py), None when it doesn't say or this is off."""
        if str(self.cfg.get("WORKSPACES", "0")).strip().lower() not in ("1", "on", "yes", "true"):
            return None
        try:
            return sbworkspace.load(tree, self.home) or sbworkspace.load(root, self.home)
        except sbworkspace.Trouble:
            return None

    def known_back(self, name):
        """How machine `name` reaches this one, as it said last."""
        return ((self.sb.read_json(os.path.join(self.home, PEERS_REL), {}) or {}).get(name) or {}).get("back") or ""

    def only_here(self, root, rel, sha):
        """Why a file or folder of a checkout here isn't what commit `sha` has, or ""."""
        def git(*a):
            return sbprojects.run_git(list(a), cwd=root, timeout=2)
        if rel and git("cat-file", "-e", f"{sha}:{rel}")[0] != 0:
            return "which isn't committed"
        rc, dirty, _ = git("status", "--porcelain", "--", rel or ".")
        if rc != 0 or dirty.strip() or rel and git("diff", "--quiet", sha, "--", rel)[0] != 0:
            return "which has changes that commit doesn't"
        return ""

    def private(self, root, text):
        """A file the text names that is in this checkout but that Git ignores, so no other checkout has it, or ""."""
        words = {w.rstrip("./") for w in WORD_RE.findall(text) if "/" in w or "." in w}
        have = sorted(w for w in words if w and ".." not in w and os.path.lexists(os.path.join(root, w)))[:100]
        out = sbprojects.run_git(["check-ignore", "--", *have], cwd=root, timeout=2)[1] if have else ""
        return out.split("\n")[0]

    def offer(self, root, sha, old=()):
        """Let other machines fetch `sha` from this checkout for a day, also once its branch has moved on: over SSH, Git
        only hands out commits a ref points to. A ref of ours does that; asking the new session to override the server's
        rule instead made one refuse. old: [(checkout, commit)] whose day is over."""
        for tree, was in old:
            sbprojects.run_git(["update-ref", "-d", "refs/treehouse/" + was], cwd=tree, timeout=2)
        return sbprojects.run_git(["update-ref", "refs/treehouse/" + sha, sha], cwd=root, timeout=2)[0] == 0

    def billing(self):
        import sbrouterusage
        return sbrouterusage.billing_for_peer(self.home)

    def local_env(self, root):
        return local_env(root)

    def origin_key(self, root):
        rc, url, _ = sbprojects.run_git(["config", "--get", "remote.origin.url"], cwd=root, timeout=2) \
            if os.path.isdir(root) else (1, "", "")
        return repo_key(url) if rc == 0 and url.strip() else ""

    def is_dir(self, path):
        return os.path.isdir(path)

    def warm(self, root):
        return any(os.path.isdir(os.path.join(root, d)) for d in WARM_DIRS)

    def empty(self, path):
        try:
            return not os.listdir(path)
        except OSError:
            return True


def survey(w, store, here, now):
    """One survey for the call. skipped rules out all remote work, bulk rules out large transfers."""
    import sbmulti
    skipped = store(lambda s: {n: "a start failed there in the last minutes" if recent(s, "bad", n, now, BAD_FOR) else "it doesn't answer"
                               for n in w.boxes if recent(s, "down", n, now, DOWN_FOR) or recent(s, "bad", n, now, BAD_FOR)})
    rows = w.numbers(here, [n for n in skipped if n != here])
    lost = [r["name"] for r in rows if not r["data"]]
    if lost:
        store(lambda s: [stamp(s, "down", n, now) for n in lost])
    rows = [r for r in rows if r["data"]]
    data = {r["name"]: r["data"] for r in rows}
    blocked = {n: reason for n, d in data.items() if n != here and (
        reason := sbbalance.unfit(w.cfg, d, DISK_FREE) or sbmulti.transfer_reason(data[here], d, bulk=False, now=now))}
    bulk = {n: reason for n, d in data.items() if n != here and (reason := sbmulti.transfer_reason(data[here], d, now=now))}
    return {"rows": rows, "data": data, "speeds": w.speeds(), "struggling": w.struggling(),
            "fit": set(data) - {here} - blocked.keys(), "skipped": {**skipped, **blocked}, "bulk": bulk}


def clones_from_here(w, here, infos, project):
    """{machine: its T3 project} for copies cloned from a folder of this machine that holds `project`."""
    mine, out = {here, w.boxes.get(here)}, {}
    for n, i in infos.items():
        for url, pid in (i.get("clones") or {}).items():
            folder = clone_of(url, mine)
            if folder and w.origin_key(folder) == project:
                out[n] = pid
    return out


# ---------- by what the task needs (lib/sbcapable.py) ----------

def told_once(store, entry, key, now, why, text=""):
    """The answer that refuses this call once so that its caller can correct it, None when it was told already: then it runs."""
    def first(s):
        if recent(s, "told", key, now, RETRY_WINDOW):
            return False
        stamp(s, "told", key, now)
        return True
    if not store(first):
        return None
    text = text or f"treehouse: {why}. Correct it and make the call again. Made again exactly as it was, it starts here as it is."
    return {**entry, "to": "", "asked": True, "why": f"asked to correct it: {why}"}, {
        "permissionDecision": "deny", "permissionDecisionReason": text}, True


def facts_at(w, tree, commit):
    """(git_facts of the declared commit, the checkout's own commit). "elsewhere": this checkout doesn't have it; another machine may."""
    now_at = w.git_facts(tree, "HEAD") or {}
    facts = w.git_facts(tree, commit) or (now_at and {**now_at, "sha": commit, "branch": "", "tip": False, "elsewhere": True})
    return facts or None, now_at.get("sha", "")


def misfit(c, own_checkout, head, ready):
    """Where the call contradicts the needs written in its task, or "". The call decides what starts, so nothing is changed silently."""
    n = c["needs"]
    if n["project"] and n["project"] != c["project"]:
        return "the needs name another project than the one the call starts in (projectId says which)"
    if n["isolation"] == "worktree" and not own_checkout:
        return "the needs ask for a checkout of its own, but the call doesn't (isolation or workspaceStrategy \"worktree\")"
    if n["commit"] and not own_checkout and head and head != n["commit"]:
        return "the needs name another commit than this checkout has, so it needs a checkout of its own (isolation or workspaceStrategy \"worktree\")"
    if n["model"] and n["model"] != c["model"]:
        return "the needs name another model than the call would start"
    if n["provider"] and c["sid"] != n["provider"]:
        driver = sbcapable.DRIVERS.get(n["provider"].lower())
        if not driver or ready.get(c["sid"], c["sid"]) != driver:
            return "the needs name another provider than the call would start"
    return ""


def paid_reasons(there, mine, sids, router_on):
    """{sign-in: why its billing rules it out on another machine}. there, mine: {sign-in: clean_sign_in} of that machine and this one."""
    out = {}
    for sid in sids:
        how = (there.get(sid) or {}).get("billing")
        if how == "api_key" and (mine.get(sid) or {}).get("billing") != "api_key":
            out[sid] = "it would use a paid key there"
        elif how and router_on and how not in ("subscription", "proxy"):
            out[sid] = "how it is paid for there isn't known"
        elif how and router_on and not sbcapable.same_sign_in(mine.get(sid), there.get(sid)):
            out[sid] = "the same account could not be verified here and there"
        elif how and router_on and mine[sid]["never"]:
            out[sid] = "that plan is set to get no new work here"
    return out


def matching_sign_ins(w, here, peers, sid, model, now):
    """Fresh evidence via the existing private _route-check. Cached project data can outlive a change of account."""
    driver = w.logins().get(sid, "")
    if not driver or w.left() < 1:
        return {}
    q = sbcapable.question(sbcapable.needs(), driver, sid, model)
    got = w.check([here, *peers], q, min(CHECK_WAIT, w.left() - 0.5))
    signs = {n: a["sign_ins"] for n, raw in got.items() if (a := sbcapable.clean_answer(raw, q, now))}
    mine = signs.get(here, {})
    return {n: {k for k, v in remote.items() if sbcapable.same_sign_in(mine.get(k), v)
                and not mine[k]["never"] and not v["never"]} for n, remote in signs.items() if n != here}


def by_needs(w, store, now, here, c):
    """The machine for a task that says what it needs: {"to" ("" for nowhere), "why", "rows": sbcapable.judge of each, "log", "prepare":
    machines to bring the project to, "known"}. Filtered first, scored after; the chosen one is asked again right before, and when it
    refuses then, one other is tried. c: what _place found out about the call. c["dry"]: nothing is counted or brought anywhere."""
    import sbmulti
    import sbrouterusage
    t0 = time.monotonic()
    n, at, facts, model, dry = {**c["needs"]}, c["at"], c["facts"] or {}, c["model"], c.get("dry")
    if not n["shell"]:       # `box run` brings the folder along and needs no T3 there
        n["project"] = "" if c["scratch"] else c["project"]
    n["commit"] = n["commit"] or facts.get("sha", "") if n["project"] else ""
    driver = w.logins().get(c["sid"]) or (c["sid"] if c["sid"] in sbcapable.PROGRAMS else "")
    q = sbcapable.question(n, driver, c["sid"], model, c["scratch"])
    bulk = n.get("transfer") or n["shell"] or c["services"]
    others, refused_by = sorted(at["fit"]), {e["to"] for e in c["tried"]}
    answers, asked, cache = {}, set(), w.answers()
    anew = c["tried"] or store(lambda s: recent(s, "told", c["key"], now, RETRY_WINDOW))      # what was missing may be there by now

    def take(x, a, ts):
        a = sbcapable.clean_answer(a, q, now)
        if a:
            answers[x] = {**a, "ts": ts}
        return a

    def ask(names):
        """Whether each answered. An answer that isn't one takes back what was known before."""
        for x in names:
            answers.pop(x, None)
            asked.add(x)
        wait = min(CHECK_WAIT, w.left() - 1)
        got = w.check(names, q, wait) if wait > 0.2 else {}
        w.keep_answers({sbcapable.question_key(x, q): answers[x] for x in names if take(x, got.get(x), now)}, now)
    # Auto needs a current account match on both ends, even during a burst of starts.
    router_on = sbrouterusage.router_enabled(w.cfg, w.home)
    for x in () if anew or router_on and not n["shell"] else [here, *others]:
        a = cache.get(sbcapable.question_key(x, q)) if isinstance(cache, dict) else None
        ts = sbcapable.number(a.get("ts")) if isinstance(a, dict) else None
        if ts is not None and 0 <= now - ts < CHECK_FRESH:
            take(x, a, ts)
    env, infos = w.later(w.envs, {}), w.later(lambda: w.infos(others), {})      # the links, and who can reach this machine
    missing = [x for x in [here, *others] if x not in answers]
    if missing:
        ask(missing)
    end = time.monotonic() + min(LINKS_WAIT, w.left() - 1)
    links, infos = env(end - time.monotonic()), infos(end - time.monotonic())
    infos = {x: sbcapable.clean_info(i) for x, i in infos.items() if isinstance(i, dict)}
    late, address, prepare = {}, {}, []
    tell = {x for x, i in infos.items() if sbtell.supported(i, links.get(x), {"id": c["parent"]})}
    clones = clones_from_here(w, here, infos, n["project"]) if n["project"] else {}

    told = {x: i for x, i in w.infos([b for b in w.boxes if b != here], wait=False).items() if isinstance(i, dict)}

    def judge_all(s):
        mine = (answers.get(here) or {}).get("sign_ins") or {}
        heard = s["heard"] = sbcapable.newest(s.get("heard"), sbcapable.observations(answers, model, sign_key), now)
        heard = s["heard"] = sbcapable.newest(heard, [e for x, i in told.items() for e in told_by(x, i, heard, model, now)], now)
        subs = sbcapable.shared(sbcapable.with_pauses(answers, heard, model, now, sign_key), s.get("sub_sent") or {}, here, now)
        coming = pending(s.get("sent") or [], now)
        room = rooms(at["rows"], at["speeds"], coming, sbmulti.PENDING_CORES, here, now)
        rows, has, enough = {}, {}, len(late) + len(refused_by) >= MAX_TRIES
        for x in [here, *(b for b in w.boxes if b != here)]:
            a = answers.get(x)
            stop = late.get(x) or ("a start was refused there" if x in refused_by else "")
            no_room = "it has no room at the moment" if room.get(x, 0) <= 0 else ""
            if x == here and not stop:
                stop = "it is busy past its limits" if at["struggling"] else no_room
            if x != here and not stop:
                copy = bulk or n["project"] and a and (not a["project"] or n["commit"] and a["commit"] is not True)
                stop = at["skipped"].get(x) or ("it doesn't answer" if x not in at["data"] else "") or (
                    at["bulk"].get(x) if copy else "") or no_room or (
                    "no sign-in to verify here" if router_on and not n["shell"] and not c["sid"] else "") or (
                    "this T3 has no link to it" if not links.get(x) and not n["shell"] else "") or (
                    "its T3 link changed" if a and a["env"] and links.get(x) and a["env"] != links[x] else "") or (
                    "other machines refused this start already" if enough else "")
            m = {"name": x, "room": room.get(x), "answer": a, "model": model, "driver": driver, "stop": stop, "chosen": c["chosen"]}
            if a:
                back = "" if x == here else (infos.get(x) or {}).get("back") or ""
                has[x] = "here" if x == here and (facts or c["scratch"]) else a["scratch"] if c["scratch"] else a["project"] or (clones.get(x) if back else "")
                clone = x != here and not a["project"] and x in clones
                if c["scratch"] and not has[x]:
                    m["stop"] = stop or "its T3 has no folder for work without a project"
                if x == here and facts.get("sha") and not facts.get("elsewhere"):
                    m["answer"] = a = {**a, "commit": True}
                signs = a["sign_ins"]
                m.update(project=has[x], cant=recent(s, "cant", f"{x}:{n['project']}", now, CANT_FOR),
                         fetch="the project's origin" if facts.get("branch") and not clone else here if back and not facts.get("elsewhere") else "",
                         origin="" if facts and not facts.get("elsewhere") else "unknown",
                         sids=[] if n["shell"] or not c["sid"] else [c["sid"]] + (
                             sorted(sid for sid, y in signs.items() if y["driver"] == driver and sid != c["sid"] and not y["never"]
                                    and y["billing"] in ("subscription", "proxy")) if router_on and driver and not c["chosen"] else []),
                         subs={sid: subs[(x, sid)] for sid in signs})
                m["paid"] = {} if x == here else paid_reasons(signs, mine, m["sids"], router_on)
                m["refused_models"] = [sid for sid in m["sids"] if recent(s, "model_bad", f"{x}:{sid}:{model}", now, BAD_FOR)]
                if c["updates"] and x != here and x not in tell:
                    m["extra"] = [sbcapable.check("updates", "no", "it can't send updates to the session that starts it")]
                elif c["services"] and x != here and (a["recipe"] != sbworkspace.recipe_id(c["services"]) or not sbworkspace.fits(
                        at["data"].get(x) or {}, c["services"]["memory_gb"], coming.get(x, 0))):
                    m["extra"] = [sbcapable.check("services", "no", "it isn't ready to run the project's database and app")]
            rows[x] = sbcapable.judge(n, m, now, PROVIDER_MAX)
        return rows, room, has

    def decide(s):
        rows, room, has = judge_all(s)
        can = sbcapable.usable(rows, here)
        if here in can:
            full = c["services"] and not sbworkspace.fits(at["data"][here], c["services"]["memory_gb"], pending(s.get("sent") or [], now).get(here, 0))
            to = choose(here, room, can - {here}, full, c["warm"], at["data"][here].get("ncpu") or 0)
        else:
            to = max(sorted(can), key=lambda x: room.get(x, 0), default="")
        if to and to not in asked and to in answers and now + time.monotonic() - t0 - answers[to]["ts"] > CHECK_AGAIN:
            return to
        if to and to != here and c["updates"] and not dry:      # reserved before the move is recorded
            address["note"] = sbtell.try_note(here, to, c["parent"], os.path.dirname(t3_base(w.home)))
            if not address["note"]:
                late.update({x: "the return address for updates couldn't be saved" for x in others})
                return decide(s)
        elsewhere = [x for x, r in rows.items() if x != here and r["state"] == "ok"]
        if not to:
            why = "no machine is known to have what it needs"
        elif to != here:
            why = f"room {room.get(to, 0):g} there, {room.get(here, 0):g} here" if here in can else \
                f"{here} can't take it: {sbcapable.why_not(rows[here]) if rows[here]['state'] != 'ok' else 'its plan is nearly used up'}"
        else:
            why = "no other machine that can run it has clearly more room" if elsewhere else "no other machine is known to have what it needs"
        for x in jobs(s, rows, room) if not dry else ():
            stamp(s, "prepare", f"{x}:{n['project']}", now)
            prepare.append(x)
        if to and not dry:
            count(s, to, now)
            if rows[to]["sub"]:
                count_sub(s, rows[to]["sub"], now, on=to)
        return {"to": to, "why": why, "rows": rows, "has": has}

    def jobs(s, rows, room):
        lack = [x for x, r in rows.items() if x != here and facts.get("url") and [k["what"] for k in r["checks"] if k["state"] != "ok"] == ["project"]
                and not recent(s, "cant", f"{x}:{n['project']}", now, CANT_FOR) and not recent(s, "prepare", f"{x}:{n['project']}", now, PREPARE_EVERY)]
        return sorted(lack, key=lambda x: (-(room.get(x) or 0), x))[:PREPARE_AT_ONCE]
    rows = store(lambda s: judge_all(s)[0])      # a remembered refusal may be mended by now
    again = [x for x in answers if x not in asked and rows[x]["state"] != "ok" and now - answers[x]["ts"] > CHECK_AGAIN]
    if again and w.left() > ASK_LEFT:
        ask(again)
    while True:
        got = store(decide)
        if isinstance(got, dict):
            break
        if w.left() < ASK_LEFT:      # nothing starts elsewhere on an old answer; here it would start anyway
            late.update({x: "there was no time to ask it again" for x in others})
            asked.add(here)
            answers.pop(here, None)
            continue
        ask([got])      # its answer is a while old: once more, now that it would really go there
        rows = store(lambda s: judge_all(s)[0])
        if got != here and rows[got]["state"] != "ok":
            late[got] = "it didn't answer right before the start" if got not in answers else "right before the start: " + sbcapable.why_not(rows[got])
            store(lambda s: got not in answers and stamp(s, "down", got, now))
    rows, to = got["rows"], got["to"]
    log = {"needs": True, "rejected": {x: sbcapable.why_not(r) for x, r in rows.items() if r["state"] == "no"},
           "unknown": {x: sbcapable.why_not(r) for x, r in rows.items() if r["state"] == "unknown"},
           "refused_at_start": sorted(late), "refused_starts": [e["id"] for e in c["tried"]]}
    return {"to": to, "why": got["why"], "rows": rows, "prepare": prepare, "log": {k: v for k, v in log.items() if v},
            "known": {"envs": links, "infos": infos, "has": got["has"], "here_only": {x for x in clones if x in answers and not answers[x]["project"]},
                      "has_commit": {x for x, a in answers.items() if a["commit"] is True},
                      "tell": tell, "address": address.get("note") or "", "sub": rows[to]["sub"] if to else ""}}


def sign_key(sid):
    """How a _route-info names a sign-in in its pauses."""
    return sbpause._hash("sign-in", sid)


def told_by(machine, info, heard, model, now):
    """What a machine's _route-info says about pauses, as sbcapable.newest takes it. It lists all of them, so what it leaves out has room."""
    rows, out = info.get("paused"), []
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict) and sbcapable.word(r.get("sign_in")) and sbpause.paused_in([{**r, "allowance": "x"}], "", model, now, same="x")]
    for key in {e["key"] for e in heard if e["machine"] == machine} | {r["sign_in"] for r in rows}:
        for scope in {"", model}:
            r = max((r for r in rows if r["sign_in"] == key and (r["scope"] == "account") == (scope == "")), key=lambda r: r["until"], default={})
            out.append({"machine": machine, "key": key, "sid": "", "driver": "", "allowance": sbcapable.word(r.get("allowance"), sbcapable.HASH_RE), "model": scope,
                        "until": r.get("until", 0), "at": r.get("at", 0), "seen": sbcapable.number(info.get("ts")) or 0})
    return out


def needs_from(a):
    """The needs `box balance --explain` was given."""
    if a.needs:
        if a.needs == "-":
            text = sys.stdin.read(1 << 20)
        else:
            with open(a.needs, errors="replace") as f:
                text = f.read()
        n = sbcapable.parse(text, key=repo_key)
        if n is None:
            raise sbcapable.Unclear("there is no treehouse-needs block in it")
        return {**n, "shell": a.shell and not n["provider"] and not n["model"]}
    return sbcapable.needs(a.project, a.commit, a.tool, "", a.provider, a.model, a.shell, key=repo_key, transfer=getattr(a, "transfer", ""))


def explain(w, n, cwd):
    """Which machines can run a task with these needs now. Asks them and starts nothing."""
    now, here = time.time(), w.here()
    state = with_state(w.home)(lambda s: json.loads(json.dumps(s)))

    def store(fn):
        return fn(state)
    facts = None if n["project"] and w.origin_key(cwd) != n["project"] else w.git_facts(cwd, n["commit"] or "HEAD")
    head = facts or n["commit"] and w.origin_key(cwd) and w.git_facts(cwd, "HEAD")
    if head and not facts:
        facts = {**head, "sha": n["commit"], "branch": "", "tip": False, "elsewhere": True}
    project = n["project"] or (repo_key(facts["url"]) if facts else "")
    try:
        th = (w.thread(None) or {}).get("model") or {}
    except Exception:  # noqa: BLE001 - no T3 here, or another version of it
        th = {}
    want, ready = n["provider"], w.logins()
    driver = sbcapable.DRIVERS.get(want.lower(), "")
    if not want and n["model"]:
        import sbrouter
        driver = (sbrouter.model_info(n["model"], sbrouter.load_model_table()) or {}).get("provider") or ""
    same = ready.get(th.get("instanceId")) == driver
    sid = want if want in ready else (th["instanceId"] if same else min((s for s, d in ready.items() if d == driver), default=driver)) \
        if driver else want or th.get("instanceId") or ""
    c = {"needs": n, "facts": facts, "scratch": False, "project": project, "sid": "" if n["shell"] else sid,
         "model": n["model"] or ("" if want else th.get("model") or ""), "explicit": bool(n["model"]), "chosen": want in ready,
         "services": None, "warm": False, "tried": [], "key": "", "request": "", "call": "", "parent": "", "updates": False, "dry": True, "at": survey(w, store, here, now)}
    got = by_needs(w, store, now, here, c)
    return sbcapable.explain({**n, "project": n["project"] if n["shell"] else project}, got["rows"], here, got["to"], got["why"])


def call_of(event):
    """(tool, its input, whether Codex asks) of a call that starts a session, or None."""
    name = str(event.get("tool_name") or "")
    tool, inp = re.split(r"__|\.", name)[-1], event.get("tool_input")
    return (tool, inp, "turn_id" in event) if tool in TOOLS and isinstance(inp, dict) and "t3" in name.lower() else None


def said_in(tool, inp, dry):
    """What the call's text says about its needs: {"needs", "unclear", "dry"}."""
    try:
        return {"needs": sbcapable.parse(call_text(tool, inp), key=repo_key) if tool != "create_threads" else None, "unclear": "", "dry": dry}
    except sbcapable.Unclear as ex:
        return {"needs": None, "unclear": str(ex), "dry": dry}


def tracked(event, dry):
    """What the ledger calls the work of this call: {"tasks", "request", "attempt", "block"}. None for a call with neither request id nor block:
    that one is never held, unless it repeats a task that had a block (place)."""
    call = call_of(event)
    if not call:
        return None
    work = work_of(event, *call[:2], said_in(*call[:2], dry and call[0] != "create_threads"))
    return work if work["request"] or work["block"] else None


def work_of(event, tool, inp, said):
    session = str(event.get("session_id") or "")
    if tool == "create_threads":
        texts = [str(t.get("prompt") or "") for t in (inp.get("threads") if isinstance(inp.get("threads"), list) else ()) if isinstance(t, dict)]
    else:
        texts = [str(inp.get("task" if tool == "delegate_task" else "message") or "")]
    block = bool(said["needs"] or said["unclear"]) and not said["dry"]
    return {"tasks": [sbstarts.task_key(session, x, sbcapable.without_block(x)) for x in texts if x.strip()], "block": block,
            "request": sbstarts.request_key(session, inp.get("clientRequestId")),
            "old": fingerprint(event.get("session_id"), tool, {"id": inp["clientRequestId"]}) if inp.get("clientRequestId") else "", "attempt": (said["needs"] or {}).get("attempt", 1) if block else None}


def names_another(w, inp):
    """Whether the call goes to another machine's T3, or to one that isn't known: that T3 doesn't know the ids of this one."""
    ts = inp.get("threads") if isinstance(inp.get("threads"), list) else ()
    named = {str(x["environmentId"]) for x in (inp, inp.get("target"), *(t.get("target") for t in ts if isinstance(t, dict)))
             if isinstance(x, dict) and x.get("environmentId")} - (w.here_ids() if w else set())
    return bool(named) and (not w or any({v: k for k, v in w.envs(wait=False).items()}.get(x) != w.here() for x in named))


def as_first(event, w, inp):
    """What the router's choice for a call was made for: the call, spaces aside, and the model its thread has."""
    def plain(v):
        return " ".join(v.split()) if isinstance(v, str) else [*map(plain, v)] if isinstance(v, list) else {k: plain(x) for k, x in v.items()} \
            if isinstance(v, dict) else v
    return fingerprint("", "", {"call": plain(inp), "model": (w.thread(event.get("session_id")) or {}).get("model")})


def place(event, w, store, now):
    """(entry for the log, hook output or None) for one tool call; (None, None) when it isn't one of ours. None as
    output: the call runs as it was."""
    call = call_of(event)
    if not call:
        return None, None
    tool, inp, codex = call
    note = w.later(lambda: limit_notes(event, tool, inp, w, now), {})
    said = said_in(tool, inp, tool != "create_threads" and w.dry_run())
    work, here, book, settled = work_of(event, tool, inp, said), w.here(), w.ledger(), {"seen": set(), "marks": {}, "refused": [], "held": None}
    w.work = work if work["request"] or work["block"] else None
    plain = {"ts": now, "tool": tool, "title": log_title(inp), "from": here, "to": "", "session": str(event.get("session_id") or "")[:40]}

    if work["request"]:
        plain["request"] = work["request"]       # may_run_here looks for it in the log

    def hold(why, text):
        return {**plain, "why": why, "duplicate": True}, {"permissionDecision": "deny", "permissionDecisionReason": text}

    def untracked():
        """The ledger is no help. T3 here can tell a repeated id itself, as long as nothing says that it went elsewhere."""
        if work["block"] or elsewhere or not may_run_here(w.home, here, work, now):
            return hold(*sbstarts.NO_LEDGER)
        store(lambda s: count(s, here, now))
        return {**plain, "to": here, "why": "the record of earlier starts can't be used, so it starts here"}, None

    def again(first):
        """The same request at the same T3, which answers with the first result. The call goes on as it came; only the router's own choice
        is made again, for the very same call. Codex takes no changed call without a yes to its question, so there not even that."""
        out = None
        if not codex and first.get("routed") and first["routed"] == as_first(event, w, inp):
            out = {"updatedInput": rewrite_subscription(tool, inp, first["sub"], w.thread(event.get("session_id")))}
        return {**plain, "to": here, "why": "the same request again: T3 here knows it", "duplicate": True}, out
    elsewhere = bool(work["request"]) and names_another(w, inp)
    if work["old"] and (work["attempt"] or 1) < 2 and store(lambda s: recent(s, "attempts", work["old"], now, RETRY_WINDOW)):
        return hold("that request was already routed", "treehouse: this request was already routed before an update. Check its original task or thread "
                    f"before starting another copy. {sbstarts.way_on([], work)}")

    def known():
        """The ledger, with a start that is only noted in the state file."""
        row = w.work and store(lambda s: noted_here(s, work, now, here))
        return [*book.read(now), *([row] if row else [])]
    try:
        rows = known()
    except sbstarts.Damaged:
        if w.work:
            return untracked()
        rows = []
    if not elsewhere and (first := sbstarts.only_here(rows, work, here)):
        return again(first)
    by_id = bool(work["request"]) and not work["block"] and not elsewhere and not any(e["block"] for e in sbstarts.same(rows, work))
    if sbstarts.against(rows, work):
        w.work, path = work, "" if codex else event.get("transcript_path")
        settled = sbstarts.settle(rows, work, now, lambda e: sbstarts.result(tool_result(path, e["call"])), lambda e: w.started(e["to"], e["id"]))
        if settled["held"]:
            if work["block"]:       # from now on this work is known by its text, whoever leaves the block out
                with contextlib.suppress(sbstarts.Damaged):
                    book.change(now, lambda rows: [e.update(block=True) for e in sbstarts.same(rows, work)])
            return hold(*settled["held"])
        store(lambda s: [stamp(s, "model_bad", f"{e['to']}:{e['sub']}:{e['model']}", now) if e["how"] == "model" else stamp(s, "bad", e["to"], now)
                         for e in settled["refused"] if e["new"] and e["to"] != here])
    entry, out, counted = _place(event, w, store, now, {**said, "tried": settled["refused"]})
    who = entry.pop("plan", ""), entry.pop("model", "")
    if work["request"]:
        entry["request"] = work["request"]
    if entry["to"] and not counted:
        store(lambda s: count(s, entry["to"], now, entry.get("n", 1)))
    if (out or {}).get("permissionDecision") == "deny":
        return entry, out
    text = note(NOTE_WAIT).get("here" if entry["to"] == here and not entry.get("sub") else "away")
    if text:
        out = {**(out or {}), "additionalContext": " ".join(x for x in ((out or {}).get("additionalContext"), text) if x)}
    if w.work:
        try:
            out, taken = reserve(event, call, w, store, now, book, settled, entry["to"], out, who, by_id)
            first = sbstarts.only_here(known(), work, here) if taken and not elsewhere else None
        except sbstarts.Damaged:
            store(lambda s: (uncount(s, entry["to"], now), [(s.get("away") or {}).pop(k, None) for k in away_keys(work)]))
            return untracked() if by_id else hold("its start couldn't be reserved", sbstarts.NO_LEDGER[1])
        if taken:
            store(lambda s: uncount(s, entry["to"], now))
            return again(first) if first else hold("the same work is being started by another call", taken)
        entry["start"] = w.start
    return entry, out


def noted_here(state, work, now, here):
    return sbstarts.noted(work, now, here, lambda k: recent(state, "local", k, now, sbstarts.KEEP))


def away_keys(work):
    """What a start on another machine is noted by in the state file: its request, and its text when it had a block."""
    return [k for k in (work["request"], *(work["tasks"] if work["block"] else ())) if k]


def may_run_here(home, here, work, now, call=""):
    """Whether a call with a request id and no block may go to this machine's T3 although it isn't reserved: not when anything says that the id
    went to another machine: the ledger, the state file or the log. It is written down in the ledger, or else in the state file ("local")."""
    def look(rows):
        live = [e for e in sbstarts.against(rows, work) if e["state"] != "refused"]
        if not live and here:
            rows.append({"task": work["tasks"][0] if work["tasks"] else "", "request": work["request"], "attempt": 1, "block": False, "to": here,
                         "id": sbstarts.new_id(), "ts": now, "state": "open", "call": call, "marked": False, "sub": "", "model": ""})
        return not any(e["block"] or here and e["to"] != here for e in live)
    book, state, may = sbstarts.Ledger(home), {}, None
    with contextlib.suppress(OSError, ValueError, RecursionError):
        with open(os.path.join(home, STATE_REL)) as f:
            state = json.load(f)
    state = state if isinstance(state, dict) else {}
    if recent(state, "attempts", work["old"], now, RETRY_WINDOW):      # routed before an update
        return False
    with contextlib.suppress(sbstarts.Damaged):
        return book.change(now, look, wait=0.2)
    with contextlib.suppress(sbstarts.Damaged):
        may = look(book.read(now))
    if may is None:
        may = not recent(state, "away", work["request"], now, sbstarts.KEEP) and not in_log(home, work, now)
    return may and note_local(home, work, now)


def note_local(home, work, now, wait=0.2):
    """The state file's own note of a start here, when the ledger takes none. False when the same work was noted as gone elsewhere: both notes are made
    under this file's lock, so of two calls at once one sees the other. As quick as the hook needs it: a lock that isn't free is left."""
    import fcntl
    import sbcommon as sb
    path, end = os.path.join(home, STATE_REL), time.monotonic() + wait
    with contextlib.suppress(OSError):
        with os.fdopen(sb.open_lock(path + ".lock"), "w") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= end:
                        return True
                    time.sleep(0.01)
            try:
                with open(path) as f:
                    state = json.load(f)
            except (FileNotFoundError, ValueError):
                state = {}
            state = state if isinstance(state, dict) else {}
            keys = [k for k in (work["request"], *work["tasks"]) if k]
            if any(recent(state, "away", k, now, sbstarts.KEEP) for k in keys):
                return False
            for key in keys:
                stamp(state, "local", key, now)
            sbbalance.write_json(path, state)
    return True


def in_log(home, work, now):
    return any(e.get("request") == work["request"] and e.get("to") and e["to"] != e.get("from") and now - e["ts"] < sbstarts.KEEP for e in read_log(home))


def reserve(event, call, w, store, now, book, settled, to, out, who, by_id):
    """The one way to a start of tracked work: (the output with the start's id in its text, "") once it is in the ledger, or (output, why it may
    not start). by_id: only its request id is tracked; on this machine T3 compares its text, which stays as it is."""
    tool, inp, codex = call
    final = (out or {}).get("updatedInput") or inp
    asks = codex and event.get("permission_mode") != "bypassPermissions" and (w.thread(event.get("session_id")) or {}).get("runtime") != "full-access"
    start = w.start = sbstarts.new_id()
    marked = None if asks or by_id and to == w.here() else with_note(tool, final, sbstarts.note(start))      # Codex takes a changed call only with a yes to its own question
    sel = (final.get("modelSelection") if tool == "t3_thread_launch" else final.get("target")) or {}

    def leave(s):
        """The last look before a start leaves this machine, and its own note, in one step (note_local)."""
        row = noted_here(s, w.work, now, w.here())
        if not row or not sbstarts.against([row], w.work):
            for k in away_keys(w.work):
                stamp(s, "away", k, now)
        return row
    taken = book.change(now, lambda rows: sbstarts.add(rows, w.work, settled, {
        "to": to, "id": start, "ts": now, "call": str(event.get("tool_use_id") or "")[:200], "marked": bool(marked),
        "sub": str(who[0] or sel.get("instanceId") or sel.get("providerInstanceId") or "")[:200], "model": str(who[1] or sel.get("model") or "")[:200],
        "routed": as_first(event, w, inp) if by_id and to == w.here() and "updatedInput" in (out or {}) else ""},
        (lambda: store(leave)) if to != w.here() else (lambda: None)),
        wait=LEDGER_WAIT if by_id else None)
    if marked and not taken:
        out = {**(out or {}), "updatedInput": marked, **({"permissionDecision": "allow"} if codex else {})}
    return out, taken


def with_note(tool, inp, note):
    """The call with `note` at the end of its (first) task, or None when it has none."""
    if tool == "create_threads":
        ts = inp.get("threads")
        return {**inp, "threads": [{**ts[0], "prompt": ts[0]["prompt"] + note}, *ts[1:]]} if isinstance(ts, list) and ts and isinstance(ts[0], dict) \
            and isinstance(ts[0].get("prompt"), str) else None
    field = "message" if tool == "t3_thread_launch" else "task"
    return {**inp, field: inp[field] + note} if isinstance(inp.get(field), str) and inp[field] else None


def uncount(state, to, now):
    """Take back count() and count_sub() of a start that didn't happen after all."""
    for lists, name in (([state.get("sent") or []], "to"), ((state.get("sub_sent") or {}).values(), "on")):
        for rows in lists:      # one of each: another call can have the same time
            one = next((e for e in reversed(rows) if e.get("ts") == now and e.get(name) == to), None)
            if one:
                rows.remove(one)
                break


def limit_notes(event, tool, inp, w, now):
    """What the caller should know about used-up plans (lib/sbpause.py), usually nothing: {"here": for a start on this machine, "away": for
    one elsewhere, where this machine's sign-in doesn't matter}."""
    th = w.thread(event.get("session_id")) or {}
    launch, own = tool == "t3_thread_launch", th.get("model") or {}
    sel = (inp.get("modelSelection") if launch else inp.get("target")) or {}
    sid, model = sel.get("instanceId" if launch else "providerInstanceId") or own.get("instanceId") or "", sel.get("model") or own.get("model") or ""
    return {"away": w.start_note(th.get("id") or "", "", model, now), "here": w.start_note(th.get("id") or "", sid, model, now)}


def _place(event, w, store, now, said):
    """Where the call starts: (entry, output, whether the start is already counted). said: said_in(), and "tried": the starts of this
    very task that were refused."""
    tool, inp, codex = call_of(event)
    here = w.here()
    entry = {"ts": now, "tool": tool, "title": log_title(inp), "from": here, "to": here,
             "session": str(event.get("session_id") or "")[:40]}
    if tool == "create_threads" and isinstance(inp.get("threads"), list):
        entry["n"] = len(inp["threads"])

    def _route_local_sub(th_local, counted=False):
        """Apply subscription routing even when staying on this machine (whenever ROUTER is enabled)."""
        import sbrouterusage
        if not sbrouterusage.router_enabled(w.cfg, w.home) or tool not in ("delegate_task", "t3_thread_launch"):
            return None
        if codex and event.get("permission_mode") != "bypassPermissions" and (th_local or {}).get("runtime") != "full-access":
            return None
        if not said["dry"] and (said["needs"] or {}).get("provider"):
            return None      # named in the block: as binding as in the call
        rst = sbrouterusage.read_state(w.home)
        local_ready = ready_logins(w.home)

        asked = (inp.get("modelSelection") if tool == "t3_thread_launch" else inp.get("target")) or {}
        model = asked.get("model") or ((th_local or {}).get("model") or {}).get("model") or ""
        stops = w.later(lambda: {sid: w.paused(sid, model, now) for sid in rst.get("subs") or {}}, {})(PLANS_WAIT)
        for sid, sub in (rst.get("subs") or {}).items():
            stop = stops.get(sid)
            if stop and isinstance(sub, dict):       # as if it had refused: the router then takes another one
                refs = sub["refusal_state"] = dict(sub.get("refusal_state") or {})
                refs["out"] = [*(refs.get("out") or ()), {"scope": "account", "until": stop["until"]}]

        def _pick_and_reserve(s):
            picked, pwhy = choose_subscription(tool, inp, th_local, rst, local_ready, now,
                                               sub_sent=s.get("sub_sent") or {}, require_ready=True)
            if picked:
                count_sub(s, picked, now)
            return picked, pwhy

        picked, pwhy = store(_pick_and_reserve)
        cur_inst = str(((th_local or {}).get("model") or {}).get("instanceId") or "")
        if picked and picked != cur_inst:
            sbrouterusage.record_start(w.home, picked, now)
            sbrouterusage.append_decision(w.home, {"ts": int(now), "tool": tool, "title": entry["title"],
                                                   "sub": picked, "label": (rst.get("subs") or {}).get(picked, {}).get("label", picked),
                                                   "machine": here, "why": pwhy})
            out = {"updatedInput": rewrite_subscription(tool, inp, picked, th_local),
                   "additionalContext": f"treehouse routed this to subscription {picked} ({pwhy})."}
            if codex:
                out["permissionDecision"] = "allow"
            return {**entry, "sub": picked, "why": pwhy}, out, counted
        if picked:
            sbrouterusage.record_start(w.home, picked, now)
        return None

    def stay(why, counted=False, allow_sub=True, th_local=None, **kw):
        if allow_sub:
            routed = _route_local_sub(th_local, counted=counted)
            if routed is not None:
                return routed
        return {**entry, "why": why, **kw}, None, counted
    seen = {}

    def look():
        """survey(), once per call."""
        if not seen:
            seen.update(survey(w, store, here, now))
        return seen

    def ask_or_stay(why, kind, **kw):
        """The start stays for a reason the caller can take away: asked about it once while this machine is nearly full."""
        import sbmulti
        at, envs = look(), w.envs(wait=False)
        room = rooms(at["rows"], at["speeds"], pending(store(lambda s: s.get("sent") or []), now), sbmulti.PENDING_CORES, here, now)
        mine = at["data"].get(here) or {}
        cores = mine.get("ncpu") or 0
        to = choose(here, room, {n for n in at["fit"] if envs.get(n)}, at["struggling"])
        if to == here or not at["struggling"] and room.get(here, 0) >= cores * NEARLY_FULL:
            return stay(why, **kw)

        call = fingerprint(entry["session"], tool, inp)
        title = fingerprint(entry["session"], tool, {"title": inp["title"]}) if inp.get("title") else call

        def first(s):
            if recent(s, "asked", call, now, ASK_EVERY):    # a repeat confirms that the work belongs here
                stamp(s, "insisted", entry["session"], now)
            if recent(s, "insisted", entry["session"], now, ASK_EVERY) or recent(s, "asked", title, now, ASK_EVERY):
                return False
            stamp(s, "asked", call, now)
            if title != call:
                stamp(s, "asked", title, now)
            return True
        if not entry["session"] or not store(first):
            return stay(why, wanted=to, **kw)
        text = ask_text(here, to, envs[to], why, kind, max(mine.get("load1") or 0, mine.get("load5") or 0), cores, room[to])
        return ({**entry, "to": "", "wanted": to, "asked": True, "why": f"asked if it can run on {to}: {why}"},
                {"permissionDecision": "deny", "permissionDecisionReason": text}, True)
    task = str(inp.get("task") or "") if tool == "delegate_task" else ""
    needs_tell = "t3_thread_send" in task.lower()
    base = os.path.dirname(t3_base(w.home))
    why = stay_reason(tool, inp)
    if why == "explicit":     # T3 knows the machine by id: count the start there
        envs = {v: k for k, v in w.envs(wait=False).items()}
        ids = [((t.get("target") or {}).get("environmentId") if tool == "create_threads" else None)
               for t in inp.get("threads") or [{}]]
        env = inp.get("environmentId") or (inp.get("target") or {}).get("environmentId") or ids[0]
        if tool != "create_threads" and (env in w.here_ids() or envs.get(env) == here):
            return ask_or_stay("the call names this machine's own T3", "explicit", allow_sub=False)
        to = envs.get(env, "")
        if task and to:
            caller = w.thread(event.get("session_id")) or {}
            allowed = not codex or event.get("permission_mode") == "bypassPermissions" or caller.get("runtime") == "full-access"
            if allowed and caller.get("id") and (not needs_tell or sbtell.parent_target(task, caller["id"])):
                info = w.infos([to], wait=False).get(to, {})
                if sbtell.supported(info, env, caller) and -60 <= now - info.get("ts", now) <= INFO_FRESH:
                    address = sbtell.try_note(here, to, caller["id"], base)
                    if address:
                        out = {"updatedInput": {**inp, "task": task + address}}
                        if codex:
                            out["permissionDecision"] = "allow"
                        return {**entry, "to": to, "why": "the caller chose the machine"}, out, False
        return stay("the caller chose the machine", allow_sub=False, to=to)
    if why == SHARED:
        return ask_or_stay(why, "shared", th_local=w.thread(event.get("session_id")))
    if why:
        return stay(why, th_local=w.thread(event.get("session_id")))
    cap, dry = None if said["dry"] else said["needs"], said["dry"]      # a dry run only watches
    if said["unclear"] and not dry:
        return told_once(store, entry, fingerprint(entry["session"], tool, inp), now,
                         f"its treehouse-needs block can't be read: {said['unclear']}") or stay("its needs can't be read")
    key, call, tried = fingerprint(entry["session"], tool, inp), str(event.get("tool_use_id") or ""), said["tried"]
    before = [] if cap or tried else store(lambda s: (s.get("moved") or {}).get(key) if recent(s, "seen", key, now, RETRY_WINDOW) else None) or []
    before = [[before, ""]] if isinstance(before, str) else before      # [[machine, tool call]]
    if before:     # a retry of a start that failed there runs here; one more of the same (three reviewers, say) doesn't
        ends = [call_result("" if codex else event.get("transcript_path"), c) for _, c in before]
        bad = next((i for i, e in enumerate(ends) if e in ("failed", "model")), None)
        if tool == "create_threads" or bad is not None or "" in ends:
            moved_to = before[len(before) - 1 if bad is None else bad][0]

            model_issue = bad is not None and ends[bad] == "model"
            if model_issue:
                selection = (inp.get("modelSelection") if tool == "t3_thread_launch" else inp.get("target")) or {}
                inherited = (w.thread(event.get("session_id")) or {}).get("model") or {}
                sid = selection.get("instanceId") or selection.get("providerInstanceId") or inherited.get("instanceId")
                model = selection.get("model") or inherited.get("model")

            def failed(s):
                if model_issue:
                    if sid and model:
                        stamp(s, "model_bad", f"{moved_to}:{sid}:{model}", now)
                elif tool != "create_threads":
                    stamp(s, "bad", moved_to, now)
                if bad is not None:
                    s["moved"][key] = [x for x in s["moved"].get(key) or [] if x != before[bad]]
            store(failed)
            w.background("_route-refresh")      # T3 knows by now if it was the link
            if not model_issue:
                return stay(f"asked again after {moved_to} was tried")
    th = w.thread(event.get("session_id"))
    if not th:
        return stay("the calling thread isn't one of T3's here")
    # Codex only takes a rewritten call together with "allow", which would also answer its permission question: only where
    # there is none. T3's full access is such a case, though Codex itself reports it as "default" (T3 lets it pass on
    # questions of MCP servers). Claude Code needs no such word.
    if codex and event.get("permission_mode") != "bypassPermissions" and th["runtime"] != "full-access":
        return stay("Codex asks before its tools run")
    if needs_tell and not sbtell.parent_target(task, th.get("id")):
        return stay("the message recipient may be a different thread", th_local=th)
    # which checkout, at which commit
    launch = tool == "t3_thread_launch"
    target = inp if launch else inp.get("target") or {}
    root = w.project_root(target["projectId"]) if target.get("projectId") else th["root"]
    if not root:
        return stay("its project isn't in T3 here")
    scratch = inp.get("scratch") is True or scratch_root(root)
    tree = root if launch or target.get("projectId") else th["worktree"] or root
    own = [] if scratch else sorted({tree, root}, key=len, reverse=True)
    text = sbcapable.without_block(call_text(tool, inp)) if cap else call_text(tool, inp)
    names = list(w.boxes)
    why = text_ties(text, names, w.home, own)
    if why and PORT_RE.search(why):
        return stay(why)
    if why:
        return ask_or_stay(why, "files" if "which is on" in why else "words")
    ws = inp.get("workspaceStrategy") if isinstance(inp.get("workspaceStrategy"), dict) else {}
    shared = not launch and inp.get("isolation") != "worktree"
    facts, sha, warm, on_origin, head = None, "", False, False, ""
    services = None if scratch else w.workspace(tree, root)     # what its database and app need, when another machine can run them
    needs = None
    if services and (word := sbworkspace.stay_word(services, text)):
        return stay(f"the task mentions {word}, which only works here")
    if scratch:
        if shared and not w.empty(th["worktree"] or root) and not scratch_root(th["worktree"] or root):
            return stay("its folder has files the other machine doesn't")
        if not launch and not shared or tool == "create_threads":
            return stay("its project isn't a git repository")
    else:
        ref = str(ws.get("baseRef") or "HEAD") if launch else "HEAD"
        if launch and ws.get("type") == "worktree":
            if not ws.get("baseRef"):
                ref, on_origin = "origin/HEAD", True
            elif ref.startswith("origin/") or ws.get("startFromOrigin") is True:
                ref, on_origin = "origin/" + ref.removeprefix("origin/"), True
        if cap and cap["commit"]:
            on_origin = False
            facts, head = facts_at(w, tree, cap["commit"])
        else:
            facts = w.git_facts(tree, "refs/remotes/" + ref if on_origin else ref)
        if not facts:
            return stay("its repository has no origin another machine can use, or not that base" if w.is_dir(tree) else
                        "its checkout isn't here any more")
        if on_origin:     # T3 fetches that branch before it makes the checkout, here or there
            facts = {**facts, "branch": "" if ref == "origin/HEAD" else ref.removeprefix("origin/"), "tip": True}
        for o, rel in own_paths(text, own, w.home):
            why = w.only_here(o, rel, facts["sha"])
            if why:
                return stay(f"the task uses {rel or 'its checkout'}, {why}")
        if launch and not ws or shared:
            why = w.checkout_ties(tree, False) if services else w.checkout_ties(tree)
            if services and inp.get("role") not in ("research", "review") and w.local_env(tree):
                needs = services
            if not why and (rel := w.private(tree, text)):
                why = f"the task uses {rel}, which Git ignores"
            if why:
                return stay(why)
        if not shared and inp.get("role") not in ("research", "review"):    # a review only reads
            why = w.local_env(root)
            if why and not services:
                return stay(why)
            needs = services if why else needs
        warm = shared and w.warm(tree)
        # T3 starts a linked delegate's checkout from whatever branch the project is on there (its newest commit on the
        # origin), so its commit is always named; a launch names its base itself
        sha = facts["sha"] if tool == "delegate_task" or not facts["tip"] or cap and cap["commit"] else ""
        if launch and sha and not inp.get("message"):
            return stay("it starts from an older commit and has no task to say so")
    if needs and (tool == "create_threads" or launch and not inp.get("message")):
        return stay("it needs its database, and this way of starting can't bring that")
    def routed(sid, on):
        import sbrouterusage
        if sid:
            sbrouterusage.record_start(w.home, sid, now)
            sbrouterusage.append_decision(w.home, {"ts": int(now), "tool": tool, "title": entry["title"], "sub": sid, "label": sid,
                                                   "machine": on, "why": "the sign-in there that can run it"})
    # the machines
    import sbmulti
    at = look()
    rows, data, speeds, struggling, fit = (at[k] for k in ("rows", "data", "speeds", "struggling", "fit"))
    if not cap:
        skipped = dict(at["skipped"])
        if needs or facts and not facts["branch"] and not on_origin:
            fit = fit - at["bulk"].keys()
            skipped.update(at["bulk"])
        if skipped:
            entry["rejected"] = skipped
    cores = data[here].get("ncpu") or 0
    parent = th["model"] or {}
    selections = [target.get("modelSelection") or {}] if launch else [target]
    if tool == "create_threads":
        selections = [t.get("target") or {} for t in inp["threads"]]
    requests = [(sel.get("instanceId" if launch else "providerInstanceId") or parent.get("instanceId"),
                 sel.get("model") or parent.get("model") or "", bool(sel.get("model"))) for sel in selections]
    project = "scratch" if scratch else repo_key(facts["url"])
    ask = {"needs": cap or sbcapable.needs(commit=sha), "facts": facts, "scratch": scratch, "project": project,
           "sid": requests[0][0] or "", "model": requests[0][1], "explicit": requests[0][2], "services": needs, "warm": warm,
           "chosen": bool(selections[0].get("instanceId" if launch else "providerInstanceId")) or bool(cap) and cap["provider"] == requests[0][0],
           "tried": tried,
           "key": key, "parent": th.get("id") or "", "updates": needs_tell}
    own_checkout = scratch or ws.get("type") == "worktree" if launch else inp.get("isolation") == "worktree"
    if dry and tool != "create_threads":       # run_hook hands it on: the second opinion never delays the start
        entry["compare"] = {**ask, "said": said["needs"], "unclear": said["unclear"], "own_checkout": own_checkout, "tree": tree}
    if cap:
        entry.update(plan=ask["sid"], model=ask["model"])       # for the ledger
        wrong = misfit(ask, own_checkout, head, w.logins() if cap["provider"] else {})
        if wrong:
            return told_once(store, entry, key, now, wrong) or stay("its needs don't fit the call", th_local=th)
    import sbrouterusage
    router_on = sbrouterusage.router_enabled(w.cfg, w.home)
    known, clones = {}, {}      # links and projects: only asked for when the work could move
    jobs = []

    def decide(s):
        """(machine, why) with the starts of this very moment counted in, and this one counted for the next; None when
        it takes `known`. Under the lock: nothing slow in here."""
        coming = pending(s.get("sent") or [], now)
        room = entry["room"] = rooms(rows, speeds, coming, sbmulti.PENDING_CORES, here, now)
        full = needs and not sbworkspace.fits(data[here], needs["memory_gb"], coming.get(here, 0))

        def best(usable, warm=warm):
            return choose(here, room, usable, struggling or full, warm, cores)

        def here_since(why):
            count(s, here, now, entry.get("n", 1))
            return here, why
        if best(fit) == here:
            return here_since("dependencies are installed here and it has room" if warm and best(fit, False) != here
                              else f"{here} has room" if room[here] else "no other machine has clearly more room")
        if not known:
            return None
        envs, infos = known["envs"], known["infos"]
        linked = {n for n in fit if envs.get(n)}
        if best(linked) == here:
            return here_since("no T3 link to the machines with more room")
        if facts and not facts["branch"] and not on_origin:     # the new session fetches the commit from this checkout
            linked = {n for n in linked if n in infos and infos[n].get("back")}
            if not linked:
                return here_since("it needs commits that are only on this machine")
        # Never automatically route a flat-rate subscription onto a remote pay-per-token API key
        local_subs = (sbrouterusage.read_state(w.home).get("subs") or {}) if os.path.exists(sbrouterusage.state_path(w.home)) else {}
        mine = known.get("billing") or {}      # without the router there is no state to ask: what the sign-in itself says

        def peer_billing_ok(n):
            pb_map = infos[n].get("billing") or {}
            prouter = infos[n].get("router") or {}
            for x, _, _ in requests:
                if not x:
                    continue
                pb = pb_map.get(x) or (prouter.get(x) or {}).get("billing")
                lb = (local_subs.get(x) or {}).get("billing") or mine.get(x)
                if pb == "api_key" and lb != "api_key":
                    return False
                if router_on and pb not in ("subscription", "proxy"):
                    return False
            return True
        rejected = {}
        for n in sorted(linked):
            if n not in infos:
                rejected[n] = "no worker information"
                continue
            info = infos[n]
            if info.get("env") and info["env"] != envs[n]:
                rejected[n] = "the T3 link changed"
            elif "ts" in info and not -60 <= now - info["ts"] <= INFO_FRESH:
                rejected[n] = "worker information is being refreshed"
            elif needs_tell and n not in known["tell"]:
                rejected[n] = "it cannot send updates to the parent thread"
            elif router_on and any(sid not in known["matches"].get(n, ()) for sid, _, _ in requests):
                rejected[n] = "the same account could not be verified here and there"
            elif not peer_billing_ok(n):
                rejected[n] = "incompatible billing"
            else:
                for sid, model, explicit in requests:
                    if recent(s, "model_bad", f"{n}:{sid}:{model}", now, BAD_FOR):
                        rejected[n] = "that model was refused recently"
                        break
                    reason = provider_reason(info, sid, model, now, explicit)
                    if reason:
                        rejected[n] = reason
                        break
        if rejected:
            entry.setdefault("rejected", {}).update(rejected)
        able = linked - rejected.keys()
        if best(able) == here:
            if not infos:
                return here_since("the machines with more room didn't say what they have")
            if rejected and set(rejected.values()) - {"no saved sign-in", "incompatible billing"}:
                return here_since("no compatible worker with more room: " + "; ".join(sorted(set(rejected.values()))))
            return here_since("its agent isn't signed in on a machine with more room")
        has = known["has"] = {n: infos[n].get("scratch") if scratch else infos[n]["projects"].get(project) for n in able}
        for n, pid in (clones if sha else {}).items():
            if n in able and not has[n] and infos[n].get("back"):
                has[n] = pid
                known["here_only"].add(n)
        # An installed project can take a lightweight task on Wi-Fi. Never prime a new clone there.
        for n in sorted(able & at["bulk"].keys()):
            if not has.get(n) or n in known["here_only"]:
                entry.setdefault("rejected", {})[n] = at["bulk"][n]
                able.remove(n)
        if needs:       # only machines that have rehearsed its services and have the memory for them
            rid = sbworkspace.recipe_id(needs)
            for n in has:
                if ((infos[n].get("workspaces") or {}).get(project) or {}).get("recipe") != rid:
                    has[n] = None
                elif not sbworkspace.fits(data[n], needs["memory_gb"], coming.get(n, 0)):
                    has[n] = None
            to = best({n for n in able if has.get(n)})
            if to == here:
                return here_since("no machine with more room is ready to run its database and app")
        # the roomiest machine that has the project or could get it: one that couldn't leaves the turn to the next
        top = best({n for n in able if has.get(n) or not recent(s, "cant", f"{n}:{project}", now, CANT_FOR)})
        if top == here:
            whys = {f"{n}: {t}" for n in able if (t := (s.get("cant_why") or {}).get(f"{n}:{project}"))}
            return here_since("the machines with more room couldn't get a copy of its project"
                              + (f" ({'; '.join(sorted(whys))})" if whys else ""))
        note = ""
        if not has.get(top) and not scratch and not needs:
            # the next best too: one copy is one machine to go to, and that one fills up
            lack = sorted((n for n in able if not has.get(n) and room[n] > 0
                           and not recent(s, "cant", f"{n}:{project}", now, CANT_FOR)), key=lambda n: (n != top, -room[n], n))
            for n in lack[:PREPARE_AT_ONCE]:
                if not recent(s, "prepare", f"{n}:{project}", now, PREPARE_EVERY):
                    stamp(s, "prepare", f"{n}:{project}", now)
                    jobs.append(n)
            note = f" ({top} has more room and is getting a copy of the project)"
        to = best({n for n in able if has.get(n)})
        if to == here:
            return here_since("the machines with more room don't have its project" + note)
        if needs_tell:
            # Reserve the address before recording a move. A failed reservation counts only here.
            known["address"] = sbtell.try_note(here, to, th["id"], base)
            if not known["address"]:
                return here_since("could not save the return address for updates")
        stamp(s, "seen", key, now)
        moved = s.setdefault("moved", {})
        moved[key] = [*(moved.get(key) if isinstance(moved.get(key), list) else []), [to, call]][-20:]
        for k in [k for k in moved if k not in s["seen"]]:
            del moved[k]
        if tool != "create_threads":      # its t3_thread_launch calls are counted when they come
            count(s, to, now)
        return to, f"room {room[to]:g} there, {room[here]:g} here" + (", which is struggling" if struggling else "") + note
    got = by_needs(w, store, now, here, {**ask, "at": at}) if cap else store(decide)
    if cap:
        entry.update(got["log"])
        entry["plan"] = got["known"]["sub"] or ask["sid"]
        if not got["to"]:
            for n in got["prepare"]:
                w.background("_route-prepare", n, stdin=json.dumps({"url": facts["url"]}))
            return told_once(store, entry, key, now, "no machine is known to have what it needs",
                             sbcapable.nowhere_text(got["rows"], here)) or stay("no machine is known to have what it needs", allow_sub=False)
        jobs, known = got["prepare"], got["known"]
        field = "message" if launch else "task"
        pinned = got["to"] == here and own_checkout and head and (launch or sha != head)
        inp = {**inp, field: inp[field] + ("\n\n" + pin_text(sha) if pinned else "")}
        got = (got["to"], got["why"])
    if got is None:
        envs = {}      # both can take seconds the first time: at once
        links = threading.Thread(target=lambda: envs.update(w.envs()), daemon=True)
        links.start()
        matches = w.later(lambda: matching_sign_ins(w, here, sorted(fit), ask["sid"], ask["model"], now), {}) if router_on else None
        infos = w.infos(sorted(fit))
        links.join()
        known.update(envs=envs, infos=infos, here_only=set(), billing=w.billing(), matches=matches(w.left() - 0.2) if matches else {})
        known["tell"] = {n for n, i in infos.items() if sbtell.supported(i, envs.get(n), th)}
        # a machine whose copy was cloned from the folder here has the project, but its origin is this machine's branches:
        # only for work whose exact commit the new session fetches from here
        clones.update(clones_from_here(w, here, infos, project) if facts and sha else {})
        got = store(decide)
    if needs and store(lambda s: not recent(s, "prepare", "services:" + project, now, PREPARE_EVERY)
                       and (stamp(s, "prepare", "services:" + project, now) or True)):
        w.background("_workspace-prepare", stdin=json.dumps({"root": root}))      # the next machine, for the next start
    for n in jobs:
        w.background("_route-prepare", n, stdin=json.dumps({"url": facts["url"]}))
    to, why = got
    cap_sub = known["sub"] if cap and known["sub"] != requests[0][0] else ""
    if to == here:
        if cap and not cap_sub and not pinned:
            return {**entry, "why": why}, None, True
        if cap:
            routed(cap_sub, here)
            out = {"updatedInput": rewrite_subscription(tool, inp, cap_sub, th) if cap_sub else inp}
            return {**entry, "why": why, **({"sub": cap_sub} if cap_sub else {})}, {**out, **({"permissionDecision": "allow"} if codex else {})}, True
        return stay(why, counted=True, th_local=th)
    source = "origin"
    if to in known["here_only"] or facts and not facts["branch"] and not on_origin and to not in known.get("has_commit", ()):
        source = shlex.quote(f"{known['infos'][to]['back']}:{tree}") + " " + sha

        def offered(s):
            day_over = [k for k, t in (s.get("offered") or {}).items() if not 0 <= now - t < 82800 and k != f"{tree}\n{sha}"]
            for k in day_over:
                del s["offered"][k]
            stamp(s, "offered", f"{tree}\n{sha}", now)
            return [k.split("\n") for k in day_over if os.path.isdir(k.split("\n")[0])]
        w.offer(tree, sha, store(offered))
    plan = {"to": to, "here": here, "env": known["envs"][to], "project": known["has"][to], "sha": sha,
            "why": why.partition(" (")[0], "base": "" if to in known["here_only"] else (facts or {}).get("branch", ""), "source": source, "dest": w.dest(to),
            "own": own, "home": w.home, "thread": th, "scratch": scratch,
            "services": sbworkspace.note(needs, here, root.replace(w.home, "~", 1), "~/" + os.path.basename(root)) if needs else ""}
    if tool == "create_threads":
        return ({**entry, "to": "", "why": f"asked to start them on {to}: {why}"},
                {"permissionDecision": "deny", "permissionDecisionReason": launches_instead(inp, plan)}, True)
    if needs:
        w.background("_workspace-go", to, stdin=json.dumps({"root": root, "tree": tree, "sha": sha}))
    rewritten = rewrite(tool, inp, plan)
    if tool == "delegate_task" and to in known["tell"]:
        rewritten["task"] += known.get("address") or sbtell.try_note(here, to, th["id"], base)
    picked_sub = cap_sub
    if cap:
        routed(cap_sub, to)
        rewritten = rewrite_subscription(tool, rewritten, cap_sub, th) if cap_sub else rewritten
    elif router_on and tool in ("delegate_task", "t3_thread_launch"):
        peer_info = (known.get("infos") or {}).get(to) or {}
        _, model, explicit = requests[0]
        peer_ready = {sid: driver for sid, driver in (peer_info.get("ready") or {}).items()
                      if sid in known["matches"].get(to, ()) and not provider_reason(peer_info, sid, model, now, explicit)
                      and (peer_info.get("billing") or {}).get(sid) in ("subscription", "proxy")}
        peer_subs = peer_info.get("router") or {}
        # Evaluate the target machine's own router/billing summary atomically under lock (never local router.json).
        peer_rst = {"subs": peer_subs, "starts": {}}

        def _pick_remote(s):
            allowed = {sid: driver for sid, driver in peer_ready.items()
                       if not recent(s, "model_bad", f"{to}:{sid}:{model}", now, BAD_FOR)}
            p, w_why = choose_subscription(tool, inp, th, peer_rst, allowed, now,
                                           sub_sent=s.get("sub_sent") or {}, require_ready=True)
            if p:
                count_sub(s, p, now)
            return p, w_why

        picked, pwhy = store(_pick_remote)
        if picked:
            picked_sub = picked
            sbrouterusage.record_start(w.home, picked, now)
            rewritten = rewrite_subscription(tool, rewritten, picked, th)
            sbrouterusage.append_decision(w.home, {"ts": int(now), "tool": tool, "title": entry["title"],
                                                   "sub": picked, "label": (peer_subs.get(picked) or {}).get("label", picked),
                                                   "machine": to, "why": pwhy})
    # Bind the checked instance even when the caller inherited it. The worker's default may be different.
    if router_on and not picked_sub and ask["sid"]:
        rewritten = rewrite_subscription(tool, rewritten, ask["sid"], th)
    out = {"updatedInput": rewritten, "additionalContext": told(plan, tool, bool(cap))}
    if codex:
        out["permissionDecision"] = "allow"
    return {**entry, "to": to, **({"sub": picked_sub} if picked_sub else {}), "why": why}, out, True


def run_hook(sb, cfg, user, home, stdin, leave=os._exit):
    """`box _balance-hook`. Always leaves by LEAVE_BY, and any trouble lets the call run as it was, except one that has to be reserved in the
    ledger: that is refused, because nobody made sure that it runs only once."""
    t0, now, first = time.monotonic(), time.time(), threading.Lock()
    event, entry, out, w, compare, work = {}, None, None, None, None, None

    def say(o):
        """The one answer. False: it was given already."""
        if not first.acquire(blocking=False):
            return False
        if o:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **o}}), flush=True)
        return True

    def held():
        mine = w and w.work or work
        if not mine or not mine["block"] and mine["request"] and not names_another(w, (call_of(event) or (0, {}))[1]) and may_run_here(home, w.here() if w else "", mine, now, str(event.get("tool_use_id") or "")[:200]):
            return None
        return {"permissionDecision": "deny", "permissionDecisionReason": sbstarts.NO_TIME[1]}

    def give_up():
        unsure = work or w and w.work      # the look itself may hang: then nothing says that an id was moved
        say(later(held, {"permissionDecision": "deny", "permissionDecisionReason": sbstarts.NO_TIME[1]} if unsure and (
            unsure["block"] or not unsure["request"]) else None)(0.4))
        leave(0)

    def late(*_):
        raise Late()
    guard = threading.Timer(LEAVE_BY, give_up)      # where the alarm can't reach: a program in C, a disk that hangs
    guard.daemon = True
    guard.start()
    try:
        signal.signal(signal.SIGALRM, late)
        signal.setitimer(signal.ITIMER_REAL, DEADLINE)
        event = json.loads(stdin.read() or "{}")
        import sbrouterusage
        work = tracked(event, os.path.exists(os.path.join(home, DRY_REL))) if isinstance(event, dict) else None
        has_multi_sub = sbrouterusage.router_enabled(cfg, home) and len((sbrouterusage.read_state(home).get("subs") or {})) >= 2
        if not isinstance(event, dict) or (not is_on(cfg, home) and not has_multi_sub) or (len(sb.boxes(cfg)) < 2 and not has_multi_sub):
            return
        w = World(sb, cfg, user, home)
        w.until = t0 + DEADLINE
        entry, out = place(event, w, with_state(home), now)
        compare = (entry or {}).pop("compare", None)
        signal.setitimer(signal.ITIMER_REAL, 0)
    except (Exception, Late) as ex:  # noqa: BLE001 - a broken hook must never stop an agent from starting a thread
        signal.setitimer(signal.ITIMER_REAL, 0)
        event = event if isinstance(event, dict) else {}
        release(w, now)
        out = held()
        inp = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        said = "took too long" if isinstance(ex, Late) else f"after an error ({type(ex).__name__})"
        entry = {"ts": now, "tool": str(event.get("tool_name") or "").rsplit("__", 1)[-1][-40:], "from": "", "to": "",
                 "title": log_title(inp),
                 "why": sbstarts.NO_TIME[0] if out else "took too long, started here" if isinstance(ex, Late) else f"started here {said}"}
        if out:
            entry["duplicate"] = True
        if isinstance(ex, Late) and w:      # what it was waiting for is ready next time
            try:
                w.background("_route-refresh")
            except OSError:
                pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        if not entry:
            guard.cancel()
    if not say(out):
        release(w, now)
        return
    try:
        if entry:
            write_log(home, {**entry, "ms": int((time.monotonic() - t0) * 1000)})
        if compare and w and entry.get("to"):
            w.background("_route-compare", stdin=json.dumps({"ask": compare, "to": entry["to"], "ts": now}))
    except OSError:
        pass
    guard.cancel()


def release(w, now):
    """The reserved start didn't get the hook's yes after all."""
    if w and w.start:
        with contextlib.suppress(sbstarts.Damaged):
            w.ledger().change(now, lambda rows: rows.__setitem__(slice(None), [e for e in rows if e["id"] != w.start]), wait=0.2)


# ---------- background jobs ----------

def route_refresh(w):
    """One at a time: a burst of starts asks for this once each."""
    import fcntl
    with open(os.path.join(w.home, STATE_REL) + ".refresh", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        here = w.here()
        sbbalance.t3_envs(w.sb, w.home, refresh=True)
        w.refresh([n for n in w.boxes if n != here], 20)


def route_compare(w, req):
    """The dry run: where a start would have gone by what its task needs, logged beside where it went. Changes nothing."""
    t0, now = time.monotonic(), time.time()
    state = with_state(w.home)(lambda s: json.loads(json.dumps(s)))
    state["sent"] = [e for e in state.get("sent") or [] if e.get("ts", 0) < req["ts"]]      # the start itself was counted already
    here = w.here()

    def store(fn):
        return fn(state)
    ask, n = req["ask"], req["ask"]["said"]
    wrong = "the block can't be read" if ask["unclear"] else ""
    if n and not wrong:       # judged as it would be without the dry run
        head = ""
        ask = {**ask, "needs": n}
        if n["commit"] and not ask["scratch"]:
            ask["facts"], head = facts_at(w, ask["tree"], n["commit"])
        ask["chosen"] = ask["chosen"] or n["provider"] == ask["sid"]
        wrong = misfit(ask, ask["own_checkout"], head, w.logins() if n["provider"] else {})
    got = {"to": "", "why": f"asked to correct it: {wrong}", "log": {}} if wrong else \
        by_needs(w, store, now, here, {**ask, "at": survey(w, store, here, now), "dry": True})
    write_log(w.home, {"ts": now, "tool": "compare", "from": here, "to": "", "real": req["to"],
                       "would": got["to"], "why": got["why"], **got["log"], "ms": int((time.monotonic() - t0) * 1000)})
    return got["to"]


def route_prepare(w, name, req, remote):
    """Clone the project on machine NAME and add it to T3 there (lib/sbprojects.py apply_one: a folder that is
    something else is left alone), then read that machine's projects again."""
    url = str(req.get("url") or "")
    base = repo_key(url).rsplit("/", 1)[-1]
    if name not in w.boxes or not sbprojects.cloneable(url) or not sbprojects.NAME_RE.fullmatch(base):
        return None
    ans = remote(w.dest(name), {"projects": [{"name": base, "url": url}]})
    row = (ans.get("results") or [{}])[0] if isinstance(ans, dict) else {}
    ok = bool(row.get("t3"))
    reason = str(row.get("note") or (ans or {}).get("error") or "?")[:160]
    if not ok:
        def cant(s):
            stamp(s, "cant", f"{name}:{repo_key(url)}", time.time())
            s["cant_why"] = {k: v for k, v in (s.get("cant_why") or {}).items() if k in s["cant"]}
            s["cant_why"][f"{name}:{repo_key(url)}"] = reason
        with_state(w.home)(cant)
    write_log(w.home, {"ts": time.time(), "tool": "prepare", "title": base, "from": w.here(), "to": "", "on": name,
                       "why": f"{base} is on {name} now" if ok else
                       f"{base} couldn't be put on {name}: " + reason})
    w.refresh([name], 20)
    return ok


# ---------- `box balance` ----------

def week(log, now):
    """The last 7 days in numbers: is this doing anything? {"starts", "moved", "chosen": the caller sent it elsewhere,
    "asked", "kept": stayed although another machine had clearly more room, "why": the commonest reasons for that}."""
    import collections
    rows = [e for e in log if now - e["ts"] < 7 * 86400 and e.get("tool") in TOOLS and not e.get("asked") and not e.get("duplicate")]
    away = [e for e in rows if e.get("to") and e.get("from") and e["to"] != e["from"]]
    chosen = [e for e in away if e.get("why") == "the caller chose the machine"]
    kept = [e for e in rows if e.get("wanted")]
    return {"starts": len(rows), "moved": len(away) - len(chosen), "chosen": len(chosen), "kept": len(kept),
            "asked": sum(1 for e in log if e.get("asked") and now - e["ts"] < 7 * 86400),
            **needs_week(log, rows, now),
            "why": [w for w, _ in collections.Counter(re.sub(r"uses \S+", "uses files", e.get("why", "")) for e in kept).most_common(3)]}


def needs_week(log, rows, now):
    """{"needs": starts whose task said what it needs, "choosing_ms": the middle one's time, "refused": refused before they
    began, "retried": of those, the ones that then started elsewhere, "compared", "differ": the dry run} of the last 7 days."""
    mine = [e for e in rows if e.get("needs")]
    times = sorted(e["ms"] for e in mine if isinstance(e.get("ms"), (int, float)))
    gone = {str(i) for e in log for i in e.get("refused_starts") or () if now - e["ts"] < 7 * 86400}
    both = [e for e in log if e.get("tool") == "compare" and now - e["ts"] < 7 * 86400]
    return {"needs": len(mine), "choosing_ms": times[len(times) // 2] if times else 0,
            "refused": len(gone) + sum(len(e.get("refused_at_start") or ()) for e in mine),
            "retried": sum(1 for e in mine if (e.get("refused_starts") or e.get("refused_at_start")) and e.get("start") not in gone),
            "compared": len(both), "differ": sum(1 for e in both if e.get("would") != e.get("real"))}


def report(w, n=15):
    import sbmulti
    log, now, here = read_log(w.home), time.time(), w.here()
    rows = w.numbers(here, []) if len(w.boxes) > 1 else []
    just = pending(sent(w.home), now)
    room = rooms([r for r in rows if r["data"]], w.speeds(), just, sbmulti.PENDING_CORES, here, now)
    return {"on": is_on(w.cfg, w.home), "machine_on": sbbalance.enabled(w.cfg), "here": here,
            "machines": [{"name": r["name"], "room": room.get(r["name"]), "cores": (r["data"] or {}).get("ncpu"),
                          "agents": (r["data"] or {}).get("agents"), "person": (r["data"] or {}).get("person"),
                          "maintenance": (r["data"] or {}).get("maintenance") is True, "recent_starts": round(just.get(r["name"], 0), 1)} for r in rows],
            "dry_run": w.dry_run(), "week": week(log, now),
            "decisions": log[-n:] if n else []}


def report_text(r):
    import sbmulti
    if not r["machine_on"]:
        lines = ["Automatic placement is off for this whole machine: every session starts where it is asked for."]
    elif not r["on"]:
        lines = ["Automatic placement is off for your account. Turn it on: box balance on"]
    else:
        lines = ["New T3 threads and delegates start on the machine with room by themselves (turn off: box balance off)."]
    for m in r["machines"]:
        if m["room"] is None:
            lines.append(f"  {m['name']:<16} doesn't answer")
            continue
        lines.append(f"  {m['name']:<16} room {m['room']:<6g} of {m['cores']} cores, {m['agents'] if m['agents'] is not None else '?'}"
                     f" agent sessions" + (f", {m['recent_starts']:g} just started" if m["recent_starts"] else "")
                     + (", marked for maintenance: gets no new work" if m.get("maintenance") else "")
                     + (", someone is using it" if m["person"] else "") + (" (here)" if m["name"] == r["here"] else ""))
    s = r.get("week") or {}
    if s.get("starts"):
        lines.append(f"Last 7 days: {s['starts']} starts, {s['moved']} moved by themselves, {s['chosen']} sent elsewhere by the agent"
                     + (f", {s['kept']} kept here although another machine had more room ({'; '.join(s['why'])})" if s["kept"] else "")
                     + (f". Agents were asked {s['asked']} times if work could move" if s["asked"] else "") + ".")
    if s.get("needs"):
        lines.append(f"{s['needs']} starts said what they need: placed in about {s['choosing_ms']} ms, {s['refused']} refused before they began, "
                     f"{s['retried']} of those started elsewhere.")
    if r.get("dry_run") or s.get("compared"):
        lines.append(f"Dry run {'on' if r.get('dry_run') else 'off'}: {s.get('compared', 0)} starts compared, {s.get('differ', 0)} would have gone "
                     "elsewhere by what they need.")
    lines.append("Latest starts:" if r["decisions"] else "No starts yet.")
    for e in reversed(r["decisions"]):
        to, frm = e.get("to"), e.get("from")
        where = ("project copy" if e.get("tool") == "prepare" else f"moved to {to}" if to and to != frm else
                 "asked to move" if str(e.get("why", "")).startswith(("asked to start", "asked if")) else
                 "refused" if e.get("asked") and not to else "stayed here")
        if e.get("duplicate"):
            where = "the same request" if to else "repeat held"
        if e.get("tool") == "compare":
            where = "dry run: the same" if e.get("would") == e.get("real") else f"dry run: {e.get('would') or 'nowhere'}"
        if e.get("why") == "the caller chose the machine":
            where = f"on {to or 'another machine'}"
        lines.append(f"  {sbmulti.ago(e['ts']):<9} {where:<22} {str(e.get('title') or e.get('tool'))[:44]:<44}  {e.get('why', '')}"
                     + (f" ({e['ms']} ms)" if "ms" in e else ""))
        if e.get("rejected"):
            lines.append("            Skipped " + "; ".join(f"{n} ({why})" for n, why in sorted(e["rejected"].items())))
        if e.get("unknown"):
            lines.append("            Not known: " + "; ".join(f"{n} ({why})" for n, why in sorted(e["unknown"].items())))
    lines.append("Subagents inside an agent's own process (Claude's Agent tool, Codex's spawn_agent) always run where the "
                 "agent runs: only their heavy commands can go elsewhere.")
    return "\n".join(lines)


def set_on(home, on):
    set_mark(os.path.join(home, OFF_REL), not on)


def set_mark(path, there):
    if not there:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "a").close()


def add_parsers(s, sb, cfg, user, home, remote):
    """The argparse hook lib/sbboxcli.py calls. remote(dest, request): `box _projects-here` on another machine."""
    def world():
        return World(sb, cfg, user, home)

    def balance(a):
        if a.explain:
            try:
                d = explain(world(), needs_from(a), os.getcwd())
            except (sbcapable.Unclear, OSError) as ex:
                sys.exit(f"The needs can't be read: {ex}")
            print(json.dumps(d) if a.json else sbcapable.explain_text(d))
            return
        if a.op:
            set_on(home, a.op == "on")
        if a.dry_run:
            set_mark(os.path.join(home, DRY_REL), a.dry_run == "on")
        r = report(world(), a.log)
        print(json.dumps(r) if a.json else report_text(r))

    def prepare(a):
        try:
            req = json.loads(sys.stdin.read(65536) or "{}")
        except ValueError:
            req = {}
        route_prepare(world(), a.name, req if isinstance(req, dict) else {}, remote)
    x = s.add_parser("balance", help="where new agent sessions started lately and why; turn automatic placement on or off")
    x.add_argument("op", nargs="?", choices=("on", "off"))
    x.add_argument("--json", action="store_true")
    x.add_argument("--log", type=int, default=15, metavar="N", help="how many of the latest starts to show")
    x.add_argument("--dry-run", choices=("on", "off"), help="also log where each start would have gone by what its task needs, "
                   "without changing where it goes")
    x.add_argument("--explain", action="store_true", help="which machines can run a task with these needs now, and why the others can't "
                   "(a task says the same in a treehouse-needs block)")
    x.add_argument("--needs", metavar="FILE", help="read the needs from a task with that block (- for stdin)")
    x.add_argument("--project", default="", help="the repository's address (default: the one of this folder)")
    x.add_argument("--commit", default="", help="the full commit id it starts from")
    x.add_argument("--tool", action="append", default=[], metavar="\"NAME >=1.2\"", help="a program it needs (repeatable)")
    x.add_argument("--provider", default="", help="claude, codex, antigravity, or the name of a sign-in in T3")
    x.add_argument("--model", default="", help="the model it needs")
    x.add_argument("--transfer", choices=["large"], default="", help="the task moves a lot of data")
    x.add_argument("--shell", action="store_true", help="it only runs a command: no AI sign-in needed (then: box run --on NAME)")
    x.set_defaults(fn=balance)
    s.add_parser("_balance-hook").set_defaults(fn=lambda a: run_hook(sb, cfg, user, home, sys.stdin))
    def info(a):
        import sbmulti
        from sbboxcore import fed_pinned
        w, back = world(), ""
        if a.asker in w.boxes:
            back = w.dest(a.asker) if sbmulti.ssh_ok(w.dest(a.asker)) else ""
        report = route_info(home, back=back)
        report["tell"] = bool(back and fed_pinned(a.asker))
        print(json.dumps(report))
    x = s.add_parser("_route-info")
    x.add_argument("asker", nargs="?", default="", help="the machine that asks")
    x.set_defaults(fn=info)
    def check(a):
        try:
            d = json.loads(sys.stdin.read(65536) or "{}")
        except ValueError:
            d = None
        q = sbcapable.clean_question(d)
        if not q:
            sys.exit(2)
        print(json.dumps(check_report(home, q)))
    s.add_parser("_route-check").set_defaults(fn=check)
    s.add_parser("_route-compare").set_defaults(fn=lambda a: route_compare(world(), json.loads(sys.stdin.read())))
    s.add_parser("_route-refresh").set_defaults(fn=lambda a: route_refresh(world()))
    x = s.add_parser("_route-prepare")
    x.add_argument("name")
    x.set_defaults(fn=prepare)
