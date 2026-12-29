"""An opt-in merge queue (#315): reviewed changes are put together, checked once and landed.

A part of `box team` (lib/sbteam.py lists them); the contract between the parts is docs/team-work.md, how the queue works
docs/team-merge.md. What it adds to the folded board: state["merge"] (queue() below). Which checks a change needs, and
running them, is lib/sbteamchecks.py. Stdlib only, runs as the calling user, and never imports sbteam: run() gets a Context.

Everything happens in a private bare copy of the repository in this account's own folder, so no checkout of a person is
ever touched. Three things decide, in this order: the remote (is the commit on the target?), the board under its lock (who
merges here now, is the task still ready?), and this account's own record of green runs. A "passed" on the board is only
news: every teammate can write there."""

import argparse
import contextlib
import fcntl
import hashlib
import heapq
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import threading
import time

import sbteamattempt
import sbteamchecks as checks
import sbteamplan
import sbteamreview

TYPES = ("merge",)
LEASE = 900           # a coordinator that died blocks the target at most this long
RENEW = 240
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~/:+-]{0,200}")
RUN = re.compile(r"[0-9a-f]{12}")
WAITING, PUSHING, HOSTED, LANDED, BACK = "queued", "pushing", "hosted", "landed", "back"
PRIORITY = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
BOARD_OUTPUT = 1500   # characters of a failing check's output that go to the task
KEEP_RUNS = 30
LOST = "isn't this run's any more"


class Stop(Exception):
    """The command can't go on; the text is for the person or agent that asked."""


class GitError(Exception):
    pass


# ---------- the board ----------

def queue(state):
    """The folded queue: entries (task id: its place), claims (who merges into a target now), pushes (by commit), runs (the
    last candidates and how they went) and counts."""
    return state.setdefault("merge", {"entries": {}, "claims": {}, "pushes": {}, "runs": [], "counts": {
        "runs": 0, "extra_runs": 0, "extra_secs": 0, "reused": 0, "landed": 0, "batches": 0, "waited": 0, "waited_most": 0}})


def place(repo, target):
    return f"{repo} {target}"


def _sha(x):
    return isinstance(x, str) and bool(SHA.fullmatch(x))


def _id(x):
    return type(x) is int and x > 0


def _members(v):
    """[[task, commit, test commit or ""], ...] as written by a push, or None."""
    if isinstance(v, list) and v and all(isinstance(m, list) and len(m) == 3 and _id(m[0]) and _sha(m[1])
                                         and (m[2] == "" or _sha(m[2])) for m in v):
        return v
    return None


NEEDS = {"submit": ("task", "place", "commit"), "withdraw": ("task",), "claim": ("place", "run"), "renew": ("place", "run"),
         "free": ("place", "run"), "result": ("place", "run", "tasks"), "back": ("place", "run", "task", "commit"),
         "push": ("place", "run", "commit", "base", "members"), "refused": ("place", "run", "commit"),
         "landed": ("place", "run", "commit", "members"), "hosted": ("place", "run", "task", "commit")}


def _whole(ev):
    """Is this event one this version understands, with every field it needs?"""
    ok = {"task": lambda: _id(ev.get("task")), "commit": lambda: _sha(ev.get("commit")), "base": lambda: _sha(ev.get("base")),
          "run": lambda: isinstance(ev.get("run"), str) and RUN.fullmatch(ev["run"]),
          "members": lambda: _members(ev.get("members")),
          "tasks": lambda: isinstance(ev.get("tasks"), list) and all(_id(t) for t in ev["tasks"]),
          "place": lambda: isinstance(ev.get("repo"), str) and REPO.fullmatch(ev["repo"])
          and isinstance(ev.get("target"), str) and checks.BRANCH.fullmatch(ev["target"])}
    op = ev.get("op")
    return isinstance(op, str) and op in NEEDS and all(ok[n]() for n in NEEDS[op])


def _text(v, n=300):
    return v[:n] if isinstance(v, str) else ""


def _live(claim, now):
    """Does a claim still hold? One that says it holds longer than any can was not written by this program."""
    return bool(claim) and now < claim["until"] <= now + LEASE + 60


def _number(v):
    return v if type(v) in (int, float) and 0 <= v < 1e9 else 0


def fold(state, ev):
    """Apply one event to the board's state."""
    q = queue(state)
    entries, t = q["entries"], ev.get("type")
    if t == "blocked" and _id(ev.get("task")) and (e := entries.get(ev["task"])) and e["state"] == BACK:
        e["told"] = True
    if t != "merge" or not _whole(ev):
        return
    op, ts = ev["op"], ev["ts"] if type(ev.get("ts")) in (int, float) else 0
    where = place(ev.get("repo"), ev.get("target"))
    if op == "submit":
        k = state["tasks"].get(ev["task"])
        if not k:
            return
        old = entries.get(ev["task"])
        if old and old["state"] == BACK and k["state"] == "blocked":
            k["state"] = "claimed" if k.get("owner") else "open"
        entries[ev["task"]] = {
            "task": ev["task"], "repo": ev["repo"], "target": ev["target"], "commit": ev["commit"],
            "test": ev["test"] if _sha(ev.get("test")) else "", "state": WAITING, "why": "", "ts": ts, "seq": ev["id"],
            "on": [x for x in ev["on"][:50] if isinstance(x, list) and len(x) == 2 and _id(x[0]) and _sha(x[1])]
            if isinstance(ev.get("on"), list) else []}
        return
    if op == "withdraw":
        if (e := entries.get(ev["task"])) and e["state"] != LANDED:
            del entries[ev["task"]]
        return
    cur = q["claims"].get(where)
    if op == "claim":
        if not _live(cur, ts) or cur["run"] == ev["run"]:
            q["claims"][where] = {"run": ev["run"], "by": ev.get("by"), "since": ts, "until": ts + LEASE}
        return
    if cur and cur["run"] == ev["run"]:
        if op == "free":
            del q["claims"][where]
        else:
            cur["until"] = max(cur["until"], ts + LEASE)
    here = lambda i, commit=None: (e if (e := entries.get(i)) and place(e["repo"], e["target"]) == where  # noqa: E731
                                   and (commit is None or e["commit"] == commit) else None)
    c = q["counts"]
    if op == "result":
        c["runs"] += _number(ev.get("spent"))
        c["extra_runs"] += _number(ev.get("extra"))
        c["extra_secs"] += _number(ev.get("extra_secs"))
        why = _text(ev.get("why"))
        q["runs"].append({"id": ev["id"], "tasks": ev["tasks"], "outcome": _text(ev.get("outcome"), 20), "why": why,
                          "check": _text(ev.get("check"), 40), "commit": _text(ev.get("commit"), 64), "ts": ts,
                          "tries": ev["tries"][:4] if isinstance(ev.get("tries"), list) else []})
        del q["runs"][:-50]
        for i in ev["tasks"]:
            if (e := here(i)) and e["state"] == WAITING:
                e["why"] = "" if ev.get("outcome") == "passed" else why
    elif op == "back":
        if (e := here(ev["task"], ev["commit"])) and e["state"] != LANDED:
            e.update(state=BACK, why=_text(ev.get("why")), kind=_text(ev.get("kind"), 20), check=_text(ev.get("check"), 40),
                     out=_text(ev.get("out"), BOARD_OUTPUT), told=False)
    elif op == "push":
        q["pushes"][ev["commit"]] = {"repo": ev["repo"], "target": ev["target"], "base": ev["base"], "commit": ev["commit"],
                                     "members": ev["members"], "state": "sent", "ts": ts, "reused": ev.get("reused") is True}
        for i, commit, _ in ev["members"]:
            if (e := here(i, commit)) and e["state"] == WAITING:
                e["state"] = PUSHING
    elif op == "refused":
        if (p := q["pushes"].get(ev["commit"])) and p["state"] == "sent":
            p["state"] = "refused"
            for i, commit, _ in p["members"]:
                if (e := here(i, commit)) and e["state"] == PUSHING:
                    e.update(state=WAITING, why=_text(ev.get("why")))
    elif op == "hosted":
        if (e := here(ev["task"], ev["commit"])) and e["state"] == WAITING:
            e.update(state=HOSTED, why="in the merge queue of the repository's host", number=_number(ev.get("number")))
    elif op == "landed":
        p, new = q["pushes"].get(ev["commit"]), 0
        for i, commit, _ in ev["members"]:
            if (e := here(i, commit)) and e["state"] != LANDED:
                e.update(state=LANDED, why="", landed=ev["commit"])
                new += 1
                waited = max(0, ts - e["ts"])
                c["waited"] += waited
                c["waited_most"] = max(c["waited_most"], waited)
                if k := state["tasks"].get(i):      # here and nowhere else a queued task is finished
                    k.update(state="done", accepted=ev["commit"], last=ts, result=f"Landed on {ev['target']} as {ev['commit'][:12]}")
        c["landed"] += new
        c["batches"] += bool(new)
        if p:
            c["reused"] += bool(new and p["reused"])
            p["state"] = "landed"


def landed(ev):
    """The tasks an event finished by landing them: as good as a `done` on each, for whoever waits for one."""
    return [m[0] for m in ev["members"]] if ev.get("type") == "merge" and ev.get("op") == "landed" and _whole(ev) else []


def not_ready(state, e):
    """Why a queued change may not be merged now, or "". The board decides again at the moment of the push."""
    k = state["tasks"].get(e["task"])
    if not k:
        return "the task isn't on the board"
    if k["state"] == "done":
        return "the task is done already"
    build = sbteamattempt.published(k) or ""
    if not build:
        return "its build isn't published"
    if build != e["commit"]:
        return "a newer commit was published: submit it again"
    test = sbteamattempt.published(k, "test") or ""
    if test != e["test"]:
        return "its independent tests changed: submit it again"
    verdict = sbteamreview.verdict(k, build, test)
    if verdict not in ("passed", "not-needed"):
        return "its review failed" if verdict == "failed" else "its review isn't finished"
    return ""


def check(state, ev):
    """Why this event may not be added now (asked under the board's lock), or None."""
    entries = queue(state)["entries"]
    if ev.get("type") == "done":
        e = entries.get(ev.get("task")) if _id(ev.get("task")) else None
        if e and e["state"] in (WAITING, PUSHING, HOSTED):
            return (f"task #{e['task']} is in the merge queue and is done once its change is on {e['target']} "
                    f"(to finish it another way: box team merge withdraw {e['task']})")
        return None
    if ev.get("type") != "merge":
        return None
    if not _whole(ev):
        return "the merge queue doesn't know this event"
    op, e = ev["op"], entries.get(ev.get("task")) if _id(ev.get("task")) else None
    if op == "submit":
        k = state["tasks"].get(ev["task"])
        if not k:
            return f"no task #{ev['task']}"
        if e and e["state"] == LANDED:
            return f"task #{ev['task']} already landed on {e['target']}"
        if e and e["state"] in (PUSHING, HOSTED):
            return f"task #{ev['task']} is landing right now"
        same = ("repo", "target", "commit", "test")
        if e and e["state"] == WAITING and [e[n] for n in same] == [ev.get(n) or "" for n in same] and e["on"] == (ev.get("on") or []):
            return f"task #{ev['task']} is already in the queue with this commit"
        new = {"task": ev["task"], "commit": ev["commit"], "test": ev.get("test") or ""}
        why = not_ready(state, new)
        return f"task #{ev['task']} can't be queued: {why}" if why else None
    if op == "withdraw":
        if not e:
            return f"task #{ev['task']} isn't in the queue"
        if e["state"] == LANDED:
            return f"task #{ev['task']} already landed"
        if e["state"] == PUSHING:
            return f"task #{ev['task']} is being pushed (`box team merge check` finds out how that ended)"
        return None
    cur, now = queue(state)["claims"].get(place(ev["repo"], ev["target"])), time.time()
    live = _live(cur, now)
    if op == "claim":
        if live and cur["run"] != ev["run"]:
            return (f"{cur['by']} is merging into {ev['target']} (for {int(now - cur['since']) // 60} min now): "
                    "wait until that's finished, then ask again")
        return None
    if not live or cur["run"] != ev["run"] or cur["by"] != ev.get("by"):
        return None if op == "free" and not cur else f"merging into {ev['target']} {LOST}"
    if op == "push":
        for i, commit, test in ev["members"]:
            m = entries.get(i)
            if not m or m["state"] != WAITING or (m["commit"], m["test"]) != (commit, test) \
                    or place(m["repo"], m["target"]) != place(ev["repo"], ev["target"]):
                return f"task #{i} changed while it was being checked"
            if why := not_ready(state, m):
                return f"task #{i} changed while it was being checked: {why}"
    return None


# ---------- text ----------

def say(v, n=200):
    """One plain line of somebody else's text: no control characters, nothing a terminal would act on."""
    v = v if isinstance(v, str) else ""
    v = v.encode("utf-8", "backslashreplace").decode()
    v = " ".join("".join(c if c.isprintable() else " " for c in v).split())
    return v if len(v) <= n else v[:n - 3] + "..."


def numbers(ids):
    return ", ".join(f"#{i}" for i in ids)


def tail(log, hide, n=BOARD_OUTPUT):
    """The end of a check's output for the board: no secrets, no paths of somebody's home folder."""
    import sbmsg
    try:
        with open(log, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 65536))
            text = checks.ANSI.sub("", f.read().decode("utf-8", "replace"))
    except OSError:
        return ""
    for path in sorted(hide, key=len, reverse=True):
        text = text.replace(path + "/", "").replace(path, ".")
    text = re.sub(r"/(?:home|Users)/[^/\s:\"']+|/root(?=/)", "~", text.replace(os.path.expanduser("~"), "~"))
    text = sbmsg.mask(text)[0]
    lines = ["".join(c if c.isprintable() or c == "\t" else " " for c in ln).rstrip() for ln in text.splitlines()]
    return "\n".join([ln for ln in lines if ln][-30:])[-n:]


# ---------- git ----------

def where_is(asked, ctx):
    """(what git fetches from, the name the board knows it by). Default: the team's own repository."""
    url = asked or ctx.repo
    if url.startswith("-") or not url.isprintable():
        raise Stop("that isn't a repository")
    if "://" not in url and os.path.isdir(url):
        url = os.path.realpath(url)
        if os.path.exists(os.path.join(url, ".git")):       # a checkout: the queue works with where it is pushed to
            r = subprocess.run(["git", "-C", url, "config", "--get", "remote.origin.url"], capture_output=True, text=True,
                               env=checks.environment(True), stdin=subprocess.DEVNULL)
            origin = r.stdout.strip()
            if r.returncode or not origin or origin.startswith("-"):
                raise Stop("that folder has no remote called origin, and a merge queue needs one")
            url = os.path.realpath(os.path.join(url, origin)) if "://" not in origin and os.path.isdir(os.path.join(url, origin)) \
                else origin
    if url.startswith("file://"):
        url = url[7:]
    if "://" not in url and os.path.isdir(url):
        url = os.path.realpath(url)
        if url == os.path.realpath(ctx.repo):
            return url, "team"
        return url, "local-" + hashlib.sha256(os.fsencode(url)).hexdigest()[:12]
    m = re.fullmatch(r"(https?|ssh|git)://(?:([^/@]*)@)?([A-Za-z0-9.-]+(?::\d+)?)/(.+)", url) \
        or re.fullmatch(r"()(?:([^/@:]+)@)?([A-Za-z0-9.-]+):(?!//)(.+)", url)
    if not m:
        raise Stop("no repository there" if asked else "the team has no repository")
    scheme, user, host, path = m.groups()
    if user and (":" in user or scheme.startswith("http")):
        raise Stop("that address has a sign-in in it: use the plain one, git finds the sign-in by itself")
    key = f"{host.lower()}/{path.strip('/').removesuffix('.git')}"
    if not REPO.fullmatch(key):
        raise Stop("that isn't a repository address")
    return url, key


class Mirror:
    """This account's own bare copy of a repository. Its configuration and hooks are nobody else's."""

    def __init__(self, ctx, url, key):
        self.ctx, self.url, self.key = ctx, url, key
        self.home = ctx.private("merge", hashlib.sha256(key.encode()).hexdigest()[:16])
        self.git_dir, self.runs = os.path.join(self.home, "repo.git"), os.path.join(self.home, "runs")
        os.makedirs(self.runs, mode=0o700, exist_ok=True)
        self.global_conf = os.path.join(self.home, "gitconfig")
        with self.locked():
            self._write_conf()
            if not os.path.exists(os.path.join(self.git_dir, "HEAD")):
                self.git("init", "-q", "--bare", self.git_dir, bare=False)

    def _write_conf(self):
        """For what needs the account's own settings (sign-ins, large-file filters): those, and leave to read the team's
        repository. Git asks for that leave because hooks of a stranger's repository run as whoever pushes; root's is safe
        (lock_repo in sbteam), one of anybody else is refused as usual."""
        quote = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'  # noqa: E731
        base = os.path.expanduser("~")
        own = [os.environ["GIT_CONFIG_GLOBAL"]] if os.environ.get("GIT_CONFIG_GLOBAL") else [
            os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(base, ".config"), "git", "config"),
            os.path.join(base, ".gitconfig")]
        text = "".join(f"[include]\n\tpath = {quote(p)}\n" for p in own)
        with contextlib.suppress(OSError):
            st = os.lstat(self.ctx.repo)
            if st.st_uid == 0 and stat.S_ISDIR(st.st_mode):
                text += f"[safe]\n\tdirectory = {quote(self.ctx.repo)}\n"
        tmp = f"{self.global_conf}.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, self.global_conf)

    @contextlib.contextmanager
    def locked(self):
        """One at a time for this account's commands: two fetches into one copy fail on each other's locks."""
        with open(os.path.join(self.home, "lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def git(self, *args, account=False, ok=(0,), data=None, env=None, bare=True, raw=False, timeout=900):
        """Run git in the copy. account: with the account's own git settings; without, the same everywhere. Hooks never run."""
        e = checks.environment(True)
        e.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file:git:http:https:ssh", GIT_NO_LAZY_FETCH="1",
                 GIT_CONFIG_GLOBAL=self.global_conf if account else os.devnull, **(env or {}))
        if account:
            e.setdefault("GIT_SSH_COMMAND", os.environ.get("GIT_SSH_COMMAND") or "ssh -oBatchMode=yes")
        else:
            e["GIT_CONFIG_NOSYSTEM"] = "1"
        cmd = ["git", *(["--git-dir", self.git_dir] if bare else []), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "commit.gpgSign=false", "-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false", "-c",
               "core.quotePath=false", "-c", "submodule.recurse=false", *args]
        try:
            r = subprocess.run(cmd, capture_output=True, env=e, timeout=timeout, cwd=self.home,
                               **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}))
        except (OSError, subprocess.TimeoutExpired):
            raise GitError("git didn't answer") from None
        if r.returncode not in ok:
            raise GitError(self.plain(r.stderr) or f"git ended with {r.returncode}")
        out = r.stdout if raw else r.stdout.decode("utf-8", "surrogateescape").strip()
        return (r.returncode, out) if len(ok) > 1 else out

    def plain(self, err):
        """What git complained about in one line, without addresses and paths."""
        text = err.decode("utf-8", "replace").replace(self.url, "the repository").replace(self.home, "")
        lines = [ln for ln in text.splitlines() if re.match(r"(remote: )?(fatal|error|ERROR)|\s*! |remote: ", ln)] or text.splitlines()
        import sbmsg
        return say(re.sub(r"/(?:home|Users)/[^/\s:\"']+", "~", sbmsg.mask(" ".join(lines[:4]))[0]), 240)

    def fetch(self, target):
        """The commit the target is at on the real remote, now."""
        with self.locked():
            self.git("fetch", "-q", "--prune", "--no-tags", "--no-write-fetch-head", self.url, "+refs/heads/*:refs/remote/*", account=True)
            if self.key != "team" and os.path.isdir(self.ctx.repo):    # where teammates' branches may be instead
                with contextlib.suppress(GitError):
                    self.git("fetch", "-q", "--prune", "--no-tags", "--no-write-fetch-head", self.ctx.repo,
                             "+refs/heads/*:refs/team/*", account=True)
        code, tip = self.git("rev-parse", "-q", "--verify", f"refs/remote/{target}^{{commit}}", ok=(0, 1, 128))
        if code:
            raise Stop(f"the repository has no branch {target}")
        return tip

    def default_target(self):
        out = self.git("ls-remote", "--symref", self.url, "HEAD", account=True)
        m = re.match(r"ref: refs/heads/(\S+)\s", out)
        return m[1] if m and checks.BRANCH.fullmatch(m[1]) and "\n" in out else "main"

    def has(self, sha):
        return self.git("cat-file", "-e", f"{sha}^{{commit}}", ok=(0, 1, 128))[0] == 0

    def within(self, sha, tip):
        """Is this commit part of what `tip` holds?"""
        return self.has(sha) and self.git("merge-base", "--is-ancestor", sha, tip, ok=(0, 1))[0] == 0

    def new_commits(self, base, sha):
        return set(self.git("rev-list", sha, "--not", base).split())

    def map(self, rev):
        """The project's list of checks as of a commit: None when it has none. Raises BadMap."""
        out = self.git("ls-tree", "-z", rev, "--", checks.FILE, raw=True)
        if not out:
            return None
        mode, kind, rest = out.split(b" ", 2)
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise checks.BadMap("it isn't an ordinary file")
        blob = rest.split(b"\t")[0].decode()
        if int(self.git("cat-file", "-s", blob)) > checks.MAX_FILE:
            raise checks.BadMap("the file is too big")
        return checks.parse(self.git("cat-file", "blob", blob, raw=True))

    def changes(self, a, b):
        """[(path, kind)] of everything that differs. A rename is the old path and the new one."""
        parts = self.git("diff-tree", "-r", "-z", "--raw", "--no-renames", a, b, raw=True).split(b"\0")
        out = []
        for head, path in zip(parts[::2], parts[1::2]):
            modes = head[1:].split()[:2]
            kind = "module" if b"160000" in modes else "link" if b"120000" in modes else ""
            out.append((path.decode("utf-8", "surrogateescape"), kind))
        return out

    def merge(self, head, sha, message, who):
        """(new commit, []) or (None, files both sides changed). Same inputs give the same commit, so a check's result fits
        the later landing."""
        code, out = self.git("merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", head, sha, ok=(0, 1, 128), raw=True)
        if code == 128:
            return None, ["(it shares no history with the target)"]
        parts = [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]
        if code:
            return None, parts[1:] or ["(unknown files)"]
        when = max(int(x) for x in self.git("show", "-s", "--format=%ct", head, sha).split())
        env = {f"GIT_{r}_{f}": v for r in ("AUTHOR", "COMMITTER") for f, v in (("NAME", who[0]), ("EMAIL", who[1]), ("DATE", f"{when} +0000"))}
        return self.git("commit-tree", parts[0], "-p", head, "-p", sha, data=message.encode("utf-8", "replace"), env=env), []

    def identity(self):
        def ask(key, default):
            return say(self.git("config", "--get", key, account=True, ok=(0, 1))[1], 100) or default
        return ask("user.name", "box team"), ask("user.email", "team@localhost")

    def checkout(self, commit, tree):
        """A fresh working copy of a candidate. Returns git's own folder for it: later commands name it outright, because a
        check can rewrite the `.git` file in the working copy."""
        with self.locked():
            self.git("worktree", "add", "-q", "--detach", "--force", tree, commit, account=True)
        with open(os.path.join(tree, ".git")) as f:
            return f.read().strip().removeprefix("gitdir: ")

    def reset(self, tree, git_dir, commit):
        """Undo what the check before left in tracked files and new ones (ignored files, such as installed packages, stay)."""
        env, link = {"GIT_DIR": git_dir, "GIT_WORK_TREE": tree}, os.path.join(tree, ".git")
        if os.path.isdir(link) and not os.path.islink(link):
            self.drop(link)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(link)
        with open(link, "x") as f:
            f.write(f"gitdir: {git_dir}\n")
        self.git("reset", "-q", "--hard", commit, account=True, env=env, bare=False)
        self.git("clean", "-q", "-ffd", account=True, env=env, bare=False)

    def drop(self, tree):
        def writable(fn, path, _):
            with contextlib.suppress(OSError):
                os.chmod(os.path.dirname(path), 0o700)
                if not os.path.islink(path):
                    os.chmod(path, 0o700)
                fn(path)
        shutil.rmtree(tree, onexc=writable)
        with self.locked(), contextlib.suppress(GitError):
            self.git("worktree", "prune", "--expire=now")

    def sweep(self):
        """Remove working copies of runs that ended without doing so. Whatever still runs holds its folder's lock, the checks
        it started included. Logs stay for the last runs."""
        rows = sorted((os.path.join(self.runs, n) for n in os.listdir(self.runs) if RUN.fullmatch(n)), key=lambda p: -os.lstat(p).st_mtime)
        for i, d in enumerate(rows):
            with contextlib.suppress(OSError), open(os.path.join(d, "lock"), "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for n in os.listdir(d):
                    if n.startswith("tree"):
                        self.drop(os.path.join(d, n))
                if i >= KEEP_RUNS:
                    shutil.rmtree(d, ignore_errors=True)

    def gone(self, run):
        """Was this one of this account's runs, and has it ended? It holds its folder's lock from before its claim."""
        try:
            with open(os.path.join(self.runs, run, "lock"), "r+") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
        except OSError:
            return False


# ---------- order ----------

def plan_of(k):
    p = k.get("plan")
    return p if isinstance(p, dict) else {}


def ids_in(v):
    return [i for i in v if _id(i)] if isinstance(v, list) else []


def arrange(state, m, conf, where, base, only=()):
    """What goes together next, in order: {"batch": [[ids that depend on each other], ...], "later": [...], "waiting":
    [{"task", "why"}], "needs": {id: ids that must land before it}, "size": the batch limit}."""
    q, tasks = queue(state), state["tasks"]
    mine = {i: e for i, e in q["entries"].items() if place(e["repo"], e["target"]) == where and e["state"] == WAITING}
    waiting, needs = {}, {}
    work = {}      # task: the commit that stands for it now, and older ones it published
    for i, k in tasks.items():
        now = (q["entries"].get(i) or {}).get("commit") or sbteamattempt.published(k) or ""
        rows = k.get("attempts") if isinstance(k.get("attempts"), list) else []
        old = {a.get("commit") for a in rows if isinstance(a, dict) and a.get("stage") == "build" and _sha(a.get("commit"))}
        work[i] = now, old - {now}
    for i, e in mine.items():
        k = tasks.get(i)
        why = not_ready(state, e)
        if not why and not all(m.has(c) for c in (e["commit"], e["test"]) if c):
            why = "its commit isn't in the repository: push it"
        if why:
            waiting[i] = why
            continue
        deps, plan = set(), plan_of(k)
        for n in ids_in(plan.get("needs")):
            if n not in tasks:
                why = f"it needs task #{n}, which isn't on the board"
            elif tasks[n]["state"] != "done" and n != i:
                deps.add(n)
        deps |= {w["task"] for w in sbteamplan.blockers(state, k) if w.get("task") in tasks and w["task"] != i}
        # A `parent` in the plan only groups tasks. Work stacked on other work shows in the history, declared or not.
        seen = {}
        for o, sha in e["on"]:
            seen.setdefault(o, set()).add(sha)
        inside = m.new_commits(base, e["commit"])
        for o, (now, old) in work.items():
            by_hand = tasks[o]["state"] == "done" and (q["entries"].get(o) or {}).get("state") != LANDED
            if o == i or now == e["commit"] or by_hand:
                continue
            old = (old | seen.get(o, set())) - {now}
            if now in inside:
                deps.add(o)
            elif stale := old & inside:
                if now and all(m.within(c, now) for c in stale):
                    deps.add(o)
                else:
                    why = f"it holds an older version of task #{o}: bring it up to date and submit it again"
        if why:
            waiting[i] = why
        else:
            needs[i] = deps - {d for d in deps if (q["entries"].get(d) or {}).get("state") == LANDED}
    ready = set(needs)
    while missing := {i: min(needs[i] - ready) for i in ready if needs[i] - ready}:
        for i, n in missing.items():
            waiting[i] = f"it waits for task #{n}" + (f" ({waiting[n]})" if n in waiting else "")
            ready.discard(i)
    if only:
        wanted, todo = set(), [i for i in only if i in ready]
        while todo:
            if (i := todo.pop()) not in wanted:
                wanted.add(i)
                todo += needs[i]
        ready = wanted
        waiting = {i: w for i, w in waiting.items() if i in only}

    def rank(i):
        return PRIORITY.get(str(plan_of(tasks[i]).get("priority")), 2), mine[i]["seq"]
    order, open_ = [], {i: len(needs[i]) for i in ready}
    heap = [(rank(i), i) for i, n in open_.items() if not n]
    heapq.heapify(heap)
    while heap:
        _, i = heapq.heappop(heap)
        order.append(i)
        for j in ready:
            if i in needs[j]:
                open_[j] -= 1
                if not open_[j]:
                    heapq.heappush(heap, (rank(j), j))
    for i in ready - set(order):
        waiting[i] = "it and another task wait for each other"
    size, freeze = conf["batch"], state.get("freeze")
    # Under a deadline smaller batches: a failure then costs fewer runs to find. What has to be checked stays the same.
    if isinstance(freeze, dict) and freeze.get("mode") == "deadline":
        size = max(1, size // 2)
    batch, later, count = [], [], 0
    for group in sorted(together(order, needs), key=lambda g: min(rank(i) for i in g)):
        if not count or count + len(group) <= size:
            batch.append(group)
            count += len(group)
        else:
            later += group
    return {"batch": batch, "later": later, "waiting": [{"task": i, "why": w} for i, w in sorted(waiting.items())],
            "needs": needs, "size": size}


def together(order, needs):
    """The ids in `order` as groups that hang together by what they need, each group still in order."""
    group = {i: i for i in order}

    def top(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i
    for i in order:
        for n in needs[i]:
            if n in group:
                group[top(i)] = top(n)
    rows = {}
    for i in order:
        rows.setdefault(top(i), []).append(i)
    return list(rows.values())


def halves(order, needs):
    """A failed batch in two: between groups that have nothing to do with each other, else the first part of the one group.
    Either way nothing in the first half needs something in the second."""
    rows = together(order, needs)
    if len(rows) > 1:
        first, half = [], len(order) / 2
        while rows and (not first or len(first) + len(rows[0]) <= half) and len(rows) > 1:
            first += rows.pop(0)
        return first, [i for g in rows for i in g]
    return order[:len(order) // 2], order[len(order) // 2:]


# ---------- one command's work ----------

class Work:
    """One coordinator's run for one repository and target."""

    def __init__(self, ctx, m, target, budget=None):
        self.ctx, self.m, self.target, self.asked_budget = ctx, m, target, budget
        self.where, self.run = place(m.key, target), secrets.token_hex(6)
        self.dir, self.lock, self.n = os.path.join(m.runs, self.run), None, 0
        self.spent, self.extra, self.extra_secs, self.splitting = 0, 0, 0.0, False
        self.landed, self.passed, self.back, self.notes = [], [], [], []
        self.proved, self.plan, self.conf, self.tip, self.who = set(), None, None, "", m.identity()

    def tell(self, op, **ev):
        """One event of this run. Stop when merging here isn't this run's business any more: somebody else goes on."""
        try:
            return self.ctx.append({"type": "merge", "op": op, "repo": self.m.key, "target": self.target, "run": self.run, **ev})
        except ValueError as e:
            if LOST in str(e):
                raise Stop(str(e)) from None
            raise

    @contextlib.contextmanager
    def folder(self):
        os.makedirs(self.dir, mode=0o700)
        with open(os.path.join(self.dir, "lock"), "w") as self.lock:
            fcntl.flock(self.lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                for n in os.listdir(self.dir):
                    if n.startswith("tree"):
                        self.m.drop(os.path.join(self.dir, n))

    @contextlib.contextmanager
    def claimed(self):
        """Nobody else merges into this target meanwhile."""
        self.m.sweep()
        old = queue(self.ctx.state())["claims"].get(self.where)
        if old and self.m.gone(old["run"]):       # this account's own run, and it is gone: no need to wait for its time to end
            with contextlib.suppress(ValueError):
                self.ctx.append({"type": "merge", "op": "free", "repo": self.m.key, "target": self.target, "run": old["run"],
                                 "text": "that run ended early"})
        with self.folder():
            try:
                self.tell("claim", text=f"merging into {self.target}")
            except ValueError as e:
                raise Stop(str(e)) from None
            end = threading.Event()

            def renew():
                while not end.wait(RENEW):
                    try:
                        self.tell("renew")
                    except (Stop, ValueError, OSError):
                        return          # somebody took over: the push will be refused
            t = threading.Thread(target=renew, daemon=True)
            t.start()
            try:
                yield
            finally:
                end.set()
                t.join()
                with contextlib.suppress(Stop, ValueError, OSError):
                    self.tell("free", text=f"finished merging into {self.target}")

    # -- putting together --

    def entries(self):
        return queue(self.ctx.state())["entries"]

    def build(self, base, order, state):
        """The candidate: {"commit", "tree", "base", "order", "steps": {id: its changes}} or {"conflict": id, "files"}."""
        head, steps, entries = base, {}, queue(state)["entries"]
        for i in order:
            e, before = entries[i], head
            for sha, what in ((e["commit"], "task"), (e["test"], "independent tests of task")):
                if not sha or self.m.within(sha, head):
                    continue
                new, files = self.m.merge(head, sha, f"Merge {what} {i} into {self.target}\n", self.who)
                if not new:
                    return {"conflict": i, "files": files}
                head = new
            steps[i] = self.m.changes(before, head) if head != before else []
        return {"commit": head, "tree": self.m.git("rev-parse", f"{head}^{{tree}}"), "base": base, "order": order, "steps": steps}

    def candidate(self, base, order, needs, state):
        """A candidate without the changes that don't fit: (candidate or None, conflicts [(id, files, with the target itself?)],
        ids that wait because of them)."""
        clashes, dropped = [], []
        while order:
            c = self.build(base, order, state)
            if "conflict" not in c:
                return c, clashes, dropped
            i = c["conflict"]
            line, todo = set(), [i]
            while todo:
                if (j := todo.pop()) not in line:
                    line.add(j)
                    todo += [n for n in needs[j] if n in order]
            alone = "conflict" in self.build(base, [j for j in order if j in line], state)
            clashes.append((i, c["files"], alone))
            gone = {i}
            for j in order:
                if needs[j] & gone:
                    gone.add(j)
            dropped += [j for j in order if j in gone and j != i]
            order = [j for j in order if j not in gone]
        return None, clashes, dropped

    def selection(self, c, state):
        """What this candidate needs: the paths decide, and anything unexpected widens it."""
        wide = []
        for i in c["order"]:
            plan = plan_of(state["tasks"][i])
            named = [p.rstrip("/") for p in plan.get("paths") or [] if isinstance(p, str) and p] if isinstance(plan.get("paths"), list) else []
            for path, _ in c["steps"][i] if named else ():
                if not any(path == p or path.startswith(p + "/") or _fits(p, path) for p in named):
                    wide.append(f"task #{i} changes {path}, which it didn't announce")
                    break
            if isinstance(plan.get("provides"), list) and plan["provides"]:
                wide.append(f"task #{i} provides {say(str(plan['provides'][0]), 60)} to other tasks")
        return checks.select(self.conf, self.m.changes(c["base"], c["commit"]), wide)

    # -- checking --

    def budget(self):
        return self.asked_budget or self.conf["budget"]

    def spend(self, extra):
        if self.spent >= self.budget():
            return False
        self.spent += 1
        self.extra += extra
        return True

    def one(self, name, copy, commit):
        """Run one check in a working copy: its result, with the log's place."""
        tree, git_dir, used = copy
        if used:
            self.m.reset(tree, git_dir, commit)
        copy[2] = True
        self.n += 1
        log = os.path.join(self.dir, f"{self.n:02d}-{name}.log")
        r = checks.run(name, self.conf["checks"][name], tree, log, keep=(self.lock.fileno(),))
        return {**r, "log": log, "tree": tree}

    def copy(self, commit):
        self.n += 1
        tree = os.path.join(self.dir, f"tree{self.n}")
        return [tree, self.m.checkout(commit, tree), False]

    def green(self, key=None, add=None):
        """This account's own record of candidates that passed. Never the board's: any teammate could write one there."""
        path = os.path.join(self.m.home, "green.json")
        try:
            with open(path) as f:
                rows = json.load(f)
            rows = rows if isinstance(rows, list) else []
        except (OSError, ValueError):
            rows = []
        if add:
            rows = [r for r in rows if r != add][-199:] + [add]
            tmp = f"{path}.{self.run}"
            with open(tmp, "w") as f:
                json.dump(rows, f)
            os.replace(tmp, path)
        return key in rows

    def examine(self, c, state):
        """Run what the candidate needs. {"outcome": passed, failed, empty, timeout, flaky, stopped or budget, "why", "check",
        "tries", "selection", ...}."""
        sel = c["selection"] = self.selection(c, state)
        extra0, secs0, spent0, copy = self.extra, self.extra_secs, self.spent, None
        out = {"outcome": "passed", "why": "", "check": "", "tries": [], "unsteady": []}
        if any(p == checks.FILE or checks.FILE.startswith(p + "/") for p, _ in self.m.changes(c["base"], c["commit"])):
            try:
                self.m.map(c["commit"])
            except checks.BadMap as e:     # landing it would leave nothing that can check the change after it
                return self.finish(c, {**out, "outcome": "failed", "check": "list of checks", "why": f"it makes the list of checks unusable: {e}"},
                                   spent0, extra0, secs0)
        done, i = {}, 0
        todo = list(sel["checks"])

        def key():
            return checks._sum([self.where, c["base"], c["commit"], c["tree"], checks.fingerprint(self.conf, sel["checks"]),
                                checks.toolchain(self.conf, sel["checks"], self.dir)])
        if self.green(key()):
            return {**out, "reused": True}
        if not self.spend(self.splitting):
            return {**out, "outcome": "budget", "why": "the limit of test runs is used up"}
        try:
            copy = self.copy(c["commit"])
            while i < len(todo):
                name = todo[i]
                i += 1
                r = done[name] = self.one(name, copy, c["commit"])
                self.extra_secs += r["secs"] if self.splitting else 0
                if r["outcome"] == "passed":
                    continue
                must = name in self.conf["required"] or self.conf["named_wide"] and name in self.conf["wide"]
                if r["outcome"] == "empty" and not must:       # it proved nothing, so everything else has to
                    sel["wide"].append(f"the check {name} found no tests to run")
                    more = checks.select(self.conf, self.m.changes(c["base"], c["commit"]), sel["wide"])
                    sel.update(more)
                    todo += [n for n in more["checks"] if n not in todo]
                    out["fallback"] = True
                    continue
                out.update(outcome=r["outcome"], why=r["why"], check=name, log=r["log"], code=r["code"])
                out["tries"] = [{"outcome": r["outcome"], "code": r["code"]}]
                if r["outcome"] in ("empty", "stopped"):
                    break
                if not self.spend(True):
                    out.update(outcome="budget", why=f"the check {name} failed ({r['why']}), and the limit of test runs is used up")
                    break
                again = self.one(name, copy, c["commit"])      # the same candidate once more, no change in between
                self.extra_secs += again["secs"]
                out["tries"].append({"outcome": again["outcome"], "code": again["code"]})
                if again["outcome"] != "passed":
                    if again["outcome"] == "stopped":
                        out.update(outcome="stopped", why=again["why"])
                    break
                out["unsteady"].append(name)
                if self.conf["flaky"] == "hold":
                    out.update(outcome="flaky", why=f"the check {name} failed ({r['why']}), then passed on the same commit")
                    break
                self.notes.append(f"The check {name} failed once, then passed on the same commit. The project allows that.")
                out.update(outcome="passed", why="", check="")
        finally:
            if copy:
                out["output"] = tail(out["log"], (copy[0], self.dir)) if out.get("log") else ""
                self.m.drop(copy[0])
        if out["outcome"] == "passed":
            self.proved |= {(c["commit"], n) for n, r in done.items() if r["outcome"] == "passed"}
            if not out["unsteady"]:
                self.green(add=key())
        elif out["outcome"] != "budget":      # kept for whoever looks into it
            with contextlib.suppress(GitError):
                self.m.git("update-ref", f"refs/failed/{self.run}-{self.n}", c["commit"])
        return self.finish(c, out, spent0, extra0, secs0)

    def finish(self, c, out, spent0, extra0, secs0):
        """Tell the board how a candidate went."""
        said = {"passed": "passed", "budget": out["why"], "flaky": f"held: {out['why']}", "stopped": f"held: {out['why']}"}.get(
            out["outcome"], f"{out['check']} failed: {out['why']}")
        out["event"] = self.tell("result", tasks=c["order"], base=c["base"], commit=c["commit"], tree=c["tree"], outcome=out["outcome"],
                                 check=out["check"], why=say("" if out["outcome"] == "passed" else said, 300), tries=out["tries"],
                                 spent=self.spent - spent0, extra=self.extra - extra0, extra_secs=round(self.extra_secs - secs0, 1),
                                 text=say(f"{numbers(c['order'])}: {said}", 300))
        return out

    def target_fails(self, base, name):
        """Does the target fail this check without the change? None: there is no run left to find out."""
        if name not in self.conf["checks"] or (base, name) in self.proved:
            return False
        if not self.spend(True):
            return None
        copy = self.copy(base)
        try:
            r = self.one(name, copy, base)
        finally:
            self.m.drop(copy[0])
        self.extra_secs += r["secs"]
        self.tell("result", tasks=[], base=base, commit=base, outcome=r["outcome"], check=name, spent=1, extra=1, extra_secs=r["secs"],
                  why=say(r["why"]), text=f"{self.target} without the change: {name} {r['outcome']}")
        if r["outcome"] == "passed":
            self.proved.add((base, name))
        return r["outcome"] != "passed"

    # -- results --

    def send_back(self, i, kind, why, state, **more):
        """Return a change to whoever built it: on the queue, and as an ordinary `blocked` so their agent hears of it."""
        e = queue(state)["entries"][i]
        out = more.pop("out", "")
        self.back.append({"task": i, "kind": kind, "why": why, **more, **({"output": out} if out else {})})
        with contextlib.suppress(ValueError):        # submitted anew meanwhile: that one gets its own turn
            self.tell("back", task=i, commit=e["commit"], kind=kind, why=say(why, 300), out=out, text=say(why, 300), **more)
        self.settle()

    def settle(self):
        """Finish what an interrupted run recorded and didn't get to say on the task itself."""
        state = self.ctx.state()
        for i, e in queue(state)["entries"].items():
            k = state["tasks"].get(i)
            if place(e["repo"], e["target"]) != self.where or not k or k["state"] == "done":
                continue
            if e["state"] == BACK and not e["told"]:
                self.attempt("fail", k, "build", e["commit"], child="failed")
                a = sbteamattempt.current(self.ctx.state()["tasks"][i])
                text = f"Merging into {e['target']}: {e['why']}. Fix it"
                if isinstance(a, dict) and a.get("state") == "published" and a.get("commit") == e["commit"]:
                    text += f", end this attempt (`box team attempt fail {i} --gen {a.get('gen')} --commit {e['commit']}`)"
                text += f", publish a new commit, then `box team merge submit {i}`."
                self.quietly({"type": "blocked", "task": i, "text": text + ("\n" + "\n".join(e["out"].splitlines()[-10:]) if e["out"] else "")})

    def attempt(self, op, k, stage, commit, **more):
        """Tell a managed attempt how its commit did. Where this account may not, its worker does it."""
        a = sbteamattempt.current(k, stage) if commit else None
        if isinstance(a, dict) and a.get("state") == "published" and a.get("commit") == commit:
            self.quietly({"type": "attempt", "op": op, "task": k["id"], "stage": stage, "gen": a.get("gen"), "launch": a.get("launch"),
                          "commit": commit, **more})

    def quietly(self, ev):
        try:
            return self.ctx.append(ev)
        except ValueError:
            return None

    def reconcile(self, tip):
        """Pushes nobody heard the end of. The remote knows."""
        q = queue(self.ctx.state())
        for p in list(q["pushes"].values()):
            if place(p["repo"], p["target"]) != self.where or p["state"] == "landed":
                continue
            waiting = [m for m in p["members"] if (e := q["entries"].get(m[0])) and e["commit"] == m[1] and e["state"] in (WAITING, PUSHING)]
            if waiting and all(self.m.within(x, tip) for x in (p["commit"], *(m[1] for m in waiting))):
                self.record(p["commit"], waiting)
            elif p["state"] == "sent":
                self.tell("refused", commit=p["commit"], why="an earlier push never arrived", text="an earlier push never arrived")
        self.settle()

    def record(self, commit, members):
        """The remote has it: the tasks are done, all at once."""
        tasks = self.ctx.state()["tasks"]
        for i, build, test in members:
            for stage, sha in (("build", build), ("test", test)) if i in tasks else ():
                self.attempt("accept", tasks[i], stage, sha)
        try:
            self.tell("landed", commit=commit, members=members, text=f"{numbers(m[0] for m in members)} landed on {self.target} as {commit[:12]}")
        except (Stop, ValueError) as e:
            raise Stop(f"{commit[:12]} is on {self.target}, but this run may not write that down ({e}). The next one will") from None
        self.landed.append({"commit": commit, "tasks": [m[0] for m in members]})

    def push(self, c, reused):
        """Land a tested candidate: "landed", "moved" or "changed". The remote only takes it while the target is still at the
        commit it was tested on."""
        if self.m.fetch(self.target) != c["base"]:
            return "moved"
        e = self.entries()
        members = [[i, e[i]["commit"], e[i]["test"]] for i in c["order"] if i in e]
        if len(members) != len(c["order"]):
            return "changed"
        try:
            self.tell("push", commit=c["commit"], base=c["base"], members=members, reused=bool(reused),
                      text=f"pushing {numbers(c['order'])} to {self.target}")
        except ValueError as err:
            self.notes.append(say(str(err)).capitalize() + ".")
            return "changed"
        why = "the remote didn't take it"
        if c["commit"] != c["base"]:
            try:
                ref = f"refs/heads/{self.target}"
                self.m.git("push", "-q", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:{c['base']}", self.m.url,
                           f"{c['commit']}:{ref}", account=True)
            except GitError as err:
                why = str(err)
        try:                                 # whatever the push said, the remote has the last word
            tip = self.m.fetch(self.target)
        except (GitError, Stop):
            raise Stop("the push was sent and the remote doesn't answer now, so nobody knows yet whether it arrived. Run the same command "
                       "again: it looks there first") from None
        if self.m.within(c["commit"], tip):
            self.record(c["commit"], members)
            return "landed"
        self.tell("refused", commit=c["commit"], why=say(f"the push was refused: {why}", 300), text=say(f"the push was refused: {why}", 300))
        if tip != c["base"]:
            return "moved"
        raise Stop(f"the remote refused the push: {why}. Nothing landed, and the changes stay in the queue")

    # -- the whole way --

    def read_map(self, publish=False):
        self.conf = opted_in(self.m, self.tip)
        if publish and (not self.conf["land"] or self.target not in self.conf["targets"]):
            raise Stop(f"this project doesn't let the queue land changes on {self.target}. `box team merge check` tests them without "
                       f"landing; a person of the project turns landing on in {checks.FILE}")

    def go(self, publish, only=()):
        """Check the next batch, or land batch after batch. Every round lands something, returns something or stops."""
        work, base, good, moved = None, "", set(), 0
        while True:
            if not work:
                if work is not None and not publish:
                    return
                self.tip = base = self.m.fetch(self.target)
                self.read_map(publish)
                self.reconcile(base)
                if publish and self.conf["land"] == "hosted":
                    return Hosted(self).go(only)
                self.splitting = False
                self.plan = arrange(self.ctx.state(), self.m, self.conf, self.where, base, only)
                if not self.plan["batch"]:
                    return
                work, good = [[i for g in self.plan["batch"] for i in g]], set()
            needs, state = self.plan["needs"], self.ctx.state()
            entries, order, there = queue(state)["entries"], [], set(good)
            for i in work.pop():
                e = entries.get(i)
                if e and e["state"] == WAITING and not not_ready(state, e) and needs[i] <= there:
                    order.append(i)
                    there.add(i)
            if not order:
                continue
            c, clashes, _ = self.candidate(base, order, needs, state)
            for i, files, alone in clashes:
                names = ", ".join(say(f, 80) for f in files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
                if alone and base == self.tip:
                    self.send_back(i, "conflict", f"it conflicts with {self.target} in {names}", state, paths=[say(f) for f in files[:20]])
                else:
                    self.held_note(i, f"it conflicts with a change that goes first, in {names}")
            if not c:
                continue
            r = self.examine(c, state)
            if r["outcome"] == "passed":
                if not publish:
                    self.passed.append({"commit": c["commit"], "base": c["base"], "tasks": c["order"], "checks": c["selection"]["checks"],
                                        "widened": [say(w) for w in c["selection"]["wide"]], "reused": bool(r.get("reused"))})
                    base = c["commit"]
                    good |= set(c["order"])
                    continue
                how = self.push(c, r.get("reused"))
                if how == "landed":
                    good |= set(c["order"])
                    self.tip = base = self.m.fetch(self.target)
                    self.read_map(publish)
                else:
                    moved += 1
                    if moved > 5:
                        raise Stop(f"{self.target} or the queue keeps changing while the changes are checked. Ask again when it's quieter")
                    work = []
                continue
            if r["outcome"] in ("flaky", "stopped", "budget"):
                raise Stop(f"{numbers(c['order'])} stay in the queue: {r['why']}" + (
                    ". `--budget` allows more" if r["outcome"] == "budget" else ""))
            if len(c["order"]) > 1:
                self.splitting = True
                first, second = halves(c["order"], needs)
                work += [second, first]
                continue
            i, name = c["order"][0], r["check"]
            broken = self.target_fails(base, name)
            if broken is None:
                raise Stop(f"#{i} stays in the queue: {name} fails, and the limit of test runs is used up before it's clear whether "
                           f"{self.target} fails it too. `--budget` allows more")
            if broken:
                raise Stop(f"{self.target} itself fails the check {name}, also without the waiting changes. Nobody's change is to blame; "
                           "repair that first")
            beside = sorted(good)
            self.send_back(i, "failed", f"the check {name} fails ({r['why']})" + (f", tested together with {numbers(beside)}" if beside else ""), state,
                           check=name, code=r.get("code"), out=r.get("output", ""), command=command(self.conf, name))

    def held_note(self, i, why):
        self.notes.append(f"Task #{i}: {why}. Its turn comes once that landed.")

    def report(self, stopped=""):
        state = self.ctx.state()
        q, plan = queue(state), self.plan or {}
        gone = {t for r in self.landed for t in r["tasks"]} | {t for r in self.passed for t in r["tasks"]} | {b["task"] for b in self.back}
        left = [i for i, e in q["entries"].items() if place(e["repo"], e["target"]) == self.where and e["state"] == WAITING and i not in gone]
        why = {w["task"]: w["why"] for w in plan.get("waiting", [])}
        return {"ok": not stopped and not self.back, "repo": self.m.key, "target": self.target, "base": self.tip, "landed": self.landed,
                "passed": self.passed, "back": self.back, "stopped": stopped, "notes": self.notes, "runs": self.spent,
                "waiting": [{"task": i, "why": why.get(i) or q["entries"][i]["why"] or "its turn comes later"} for i in left],
                "logs": self.dir}


def _fits(pattern, path):
    """Does a pattern a task announced cover the path? Teammates write these: one that isn't valid covers nothing."""
    try:
        return checks.matches(pattern, path)
    except checks.BadMap:
        return False


def command(conf, name):
    return say(" ".join(conf["checks"][name]["run"]), 200) if name in conf["checks"] else ""


def opted_in(m, tip):
    """The project's list of checks at the target. Raises Stop when there is none, or when it can't be trusted."""
    try:
        conf = m.map(tip)
    except checks.BadMap as e:
        raise Stop(f"the project's list of checks ({checks.FILE}) can't be used, so nothing can be checked: {e}") from None
    if conf is None:
        raise Stop(f"this project hasn't turned the merge queue on. It does so with a file {checks.FILE} on the target branch")
    return conf


class Hosted:
    """The repository's host has a merge queue of its own (GitHub): reviewed changes go there, one pull request each, and its
    result counts. It runs the required checks and asks for the approvals; nothing is pushed from here."""

    ASK = """query($owner:String!,$name:String!,$sha:GitObjectID!,$branch:String!){repository(owner:$owner,name:$name){
mergeQueue(branch:$branch){id} object(oid:$sha){... on Commit{associatedPullRequests(first:20){nodes{number state headRefOid
baseRefName isInMergeQueue autoMergeRequest{enabledAt} mergeCommit{oid}}}}}}}"""

    def __init__(self, work):
        self.w = work
        parts = work.m.key.split("/")
        if len(parts) != 3:
            raise Stop("the project says its host has a merge queue, but this repository isn't on such a host")
        self.host, self.owner, self.name = parts

    def gh(self, *args):
        try:
            r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                               env={**checks.environment(True), "GH_PROMPT_DISABLED": "1", "GH_HOST": self.host})
        except (OSError, subprocess.TimeoutExpired):
            raise Stop("the GitHub command line didn't answer") from None
        return r.returncode, r.stdout, self.w.m.plain(r.stderr.encode())

    def look(self, sha):
        """The pull request whose head is exactly this commit, or None."""
        code, out, err = self.gh("api", "graphql", "-f", f"query={self.ASK}", "-f", f"owner={self.owner}", "-f", f"name={self.name}",
                                 "-f", f"sha={sha}", "-f", f"branch={self.w.target}")
        try:
            repo = json.loads(out)["data"]["repository"]
            queue_there, found = repo["mergeQueue"], repo["object"]
        except (ValueError, KeyError, TypeError):
            raise Stop(f"GitHub didn't say how its merge queue stands: {err or f'exit code {code}'}") from None
        if not queue_there:        # without one, "merge" would mean merging right now, untested together
            raise Stop(f"{self.w.target} has no merge queue on its host, though the project says so")
        rows = ((found or {}).get("associatedPullRequests") or {}).get("nodes") or []
        return next((p for p in rows if p.get("headRefOid") == sha and p.get("baseRefName") == self.w.target), None)

    def go(self, only):
        w = self.w
        state = w.ctx.state()
        for i, e in list(queue(state)["entries"].items()):
            if place(e["repo"], e["target"]) == w.where and e["state"] == HOSTED:
                self.follow(i, e, state)
        w.plan = arrange(w.ctx.state(), w.m, w.conf, w.where, w.tip, only)
        for i in [i for g in w.plan["batch"] for i in g] + w.plan["later"]:
            state = w.ctx.state()
            e = queue(state)["entries"][i]
            if w.plan["needs"][i]:
                w.plan["waiting"].append({"task": i, "why": f"it waits for {numbers(sorted(w.plan['needs'][i]))} to land"})
            elif e["test"] and not w.m.within(e["test"], e["commit"]):
                w.plan["waiting"].append({"task": i, "why": "its independent tests aren't part of its commit, and the host merges only that"})
            else:
                self.hand_over(i, e, state)

    def follow(self, i, e, state):
        """How a change does that was handed over before. True when that is settled or still running."""
        p = self.look(e["commit"])
        if p and p.get("state") == "MERGED":
            oid = (p.get("mergeCommit") or {}).get("oid")
            if _sha(oid) and self.w.m.within(oid, self.w.m.fetch(self.w.target)):
                self.w.record(oid, [[i, e["commit"], e["test"]]])
            else:
                self.w.notes.append(f"The host says #{i} is merged, but it isn't on {self.w.target} yet.")
        elif p and p.get("state") == "OPEN" and (p.get("isInMergeQueue") or p.get("autoMergeRequest")):
            self.w.notes.append(f"Task #{i} is in the host's merge queue.")
        elif e["state"] == HOSTED:
            self.w.send_back(i, "hosted", "the host's merge queue took it out again: its pull request says why", state)
        else:
            return False
        return True

    def hand_over(self, i, e, state):
        w, p = self.w, self.look(e["commit"])
        if not p or p.get("state") == "CLOSED":
            w.plan["waiting"].append({"task": i, "why": f"no open pull request into {w.target} has exactly its commit"})
            return
        if p.get("state") == "OPEN" and not (p.get("isInMergeQueue") or p.get("autoMergeRequest")):
            if why := not_ready(w.ctx.state(), e):
                w.plan["waiting"].append({"task": i, "why": why})
                return
            code, _, err = self.gh("pr", "merge", str(int(p["number"])), "-R", f"{self.host}/{self.owner}/{self.name}",
                                   "--match-head-commit", e["commit"])
            p = self.look(e["commit"])        # the answer can get lost; what the host shows counts
            if not p or p.get("state") == "OPEN" and not (p.get("isInMergeQueue") or p.get("autoMergeRequest")):
                w.plan["waiting"].append({"task": i, "why": f"the host didn't take it: {err or f'exit code {code}'}"})
                return
        with contextlib.suppress(ValueError):
            w.tell("hosted", task=i, commit=e["commit"], number=p["number"], text=f"#{i} is in the host's merge queue")
        self.follow(i, {**e, "state": HOSTED}, w.ctx.state())


# ---------- commands ----------

def arguments(sub, commands):
    """Add this part's commands to argparse's subparsers, and its options to the ones in `commands` (task, claim)."""
    x = sub.add_parser("merge", help="put reviewed changes together, check them once and land them",
                       description="Put the published changes of tasks together, check them once and land them. Only for projects that "
                                   f"have a file {checks.FILE} on the target branch. preview changes nothing; check tests and pushes "
                                   "nothing; land pushes, where the project allows it.")
    x.add_argument("op", choices=["submit", "withdraw", "preview", "check", "land", "status"])
    x.add_argument("ids", nargs="*", type=int, metavar="ID", help="tasks (preview, check and land: only these and what they need)")
    x.add_argument("--repo", help="a repository's address, or a folder of yours whose origin it is (default: the team's repository)")
    x.add_argument("--target", help="the branch changes go to (default: the repository's main one)")
    x.add_argument("--budget", type=int, help="how many test runs this may take at most, retries and splits included")
    x.add_argument("--focused", action="store_true", help="check: only what the changed files need, for a worker's own check")
    x.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON output")


def fields(a, ctx):
    """What this part's options add to the event of an ordinary command."""
    return {}


def run(a, ctx):
    """Do the command if it is this part's: its exit code. None: not mine."""
    if a.cmd != "merge":
        return None
    old = None
    if threading.current_thread() is threading.main_thread():     # ended from outside: checks stop and the target is freed too
        def leave(*_):
            raise SystemExit(143)
        old = signal.signal(signal.SIGTERM, leave)
    try:
        return OPS[a.op](a, ctx)
    except (Stop, GitError) as e:
        text = str(e)
        ctx.out({"ok": False, "error": text}, f"box team merge {a.op}: {text}")
        return 1
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)


def _open(a, ctx):
    if a.budget is not None and not 1 <= a.budget <= 1000:
        raise Stop("--budget is a number from 1 to 1000")
    if a.target and not checks.BRANCH.fullmatch(a.target):
        raise Stop("that isn't a branch name")
    if a.focused and (a.op != "check" or not a.ids):
        raise Stop("--focused goes with check and the tasks to check")
    m = Mirror(ctx, *where_is(a.repo, ctx))
    return m, a.target or m.default_target()


def cmd_submit(a, ctx):
    if not a.ids:
        raise Stop("which tasks? box team merge submit ID ...")
    m, target = _open(a, ctx)
    tip = m.fetch(target)
    opted_in(m, tip)
    rows = []
    for i in dict.fromkeys(a.ids):
        state = ctx.state()
        k = state["tasks"].get(i)
        if not k:
            rows.append({"task": i, "ok": False, "error": f"no task #{i}"})
            continue
        build, test = sbteamattempt.published(k) or "", sbteamattempt.published(k, "test") or ""
        if not _sha(build):
            rows.append({"task": i, "ok": False, "error": f"task #{i} has no published build yet"})
            continue
        if not all(m.has(c) for c in (build, test) if c):
            rows.append({"task": i, "ok": False, "error": f"the commit of task #{i} isn't in the repository: push its branch first"})
            continue
        ev = {"type": "merge", "op": "submit", "task": i, "repo": m.key, "target": target, "commit": build, "text": f"for {target}"}
        if test:
            ev["test"] = test
        inside = m.new_commits(tip, build)       # which revision of whose work it stands on
        on = [[o, sha] for o, other in state["tasks"].items() if o != i and (sha := sbteamattempt.published(other)) in inside and sha != build]
        if on:
            ev["on"] = on[:50]
        try:
            ctx.append(ev)
            rows.append({"task": i, "ok": True, "commit": build, "note": f"#{i} is in the queue for {target}"})
        except ValueError as e:
            e2 = queue(ctx.state())["entries"].get(i)      # asked again after a lost answer: that's fine, and nothing changed
            same = bool(e2 and e2["commit"] == build and (e2["repo"], e2["target"]) == (m.key, target)
                        and e2["state"] in (WAITING, PUSHING, HOSTED, LANDED))
            rows.append({"task": i, "ok": same, "commit": build, "note" if same else "error": str(e)})
    ok = all(r["ok"] for r in rows)
    ctx.out({"ok": ok, "repo": m.key, "target": target, "tasks": rows}, "\n".join(r.get("note") or r["error"] for r in rows))
    return 0 if ok else 1


def cmd_withdraw(a, ctx):
    if not a.ids:
        raise Stop("which tasks? box team merge withdraw ID ...")
    rows = []
    for i in dict.fromkeys(a.ids):
        try:
            ctx.append({"type": "merge", "op": "withdraw", "task": i, "text": "out of the merge queue"})
            rows.append({"task": i, "ok": True, "note": f"#{i} is out of the queue"})
        except ValueError as e:
            rows.append({"task": i, "ok": False, "error": str(e)})
    ok = all(r["ok"] for r in rows)
    ctx.out({"ok": ok, "tasks": rows}, "\n".join(r.get("note") or r["error"] for r in rows))
    return 0 if ok else 1


def known(a, ctx, where):
    entries = queue(ctx.state())["entries"]
    for i in a.ids:
        e = entries.get(i)
        if not e or place(e["repo"], e["target"]) != where:
            raise Stop(f"task #{i} isn't in this queue (box team merge submit {i})")


def cmd_preview(a, ctx):
    """What would happen, in which order and why. The board, the remote and every checkout stay as they are."""
    m, target = _open(a, ctx)
    w = Work(ctx, m, target)
    known(a, ctx, w.where)
    w.tip = m.fetch(target)
    w.conf = opted_in(m, w.tip)
    state = ctx.state()
    p = arrange(state, m, w.conf, w.where, w.tip, a.ids)
    c, clashes, dropped = w.candidate(w.tip, [i for g in p["batch"] for i in g], p["needs"], state)
    res = {"ok": True, "repo": m.key, "target": target, "base": w.tip, "land": w.conf["land"] if target in w.conf["targets"] else False,
           "batch": [], "checks": [], "widened": [], "later": p["later"], "waiting": p["waiting"],
           "conflicts": [{"task": i, "paths": [say(f) for f in files[:20]], "with": target if alone else "a change that goes first"}
                         for i, files, alone in clashes],
           "unconfirmed": [x["commit"] for x in queue(state)["pushes"].values() if x["state"] == "sent" and place(x["repo"], x["target"]) == w.where]}
    res["waiting"] += [{"task": i, "why": "it needs a change that conflicts"} for i in dropped]
    if c:
        sel = w.selection(c, state)
        res["batch"] = [{"task": i, "title": say(state["tasks"][i]["title"], 100), "needs": sorted(p["needs"][i])} for i in c["order"]]
        res["checks"] = [{"check": n, "command": command(w.conf, n), "why": say(sel["why"][n])} for n in sel["checks"]]
        res["widened"] = [say(x) for x in sel["wide"]]
    lines = [f"Into {target}, checked once together, in this order:" if c else f"Nothing is ready to go into {target}."]
    lines += [f"  #{b['task']} {b['title']}" + (f" (after {numbers(b['needs'])})" if b["needs"] else "") for b in res["batch"]]
    lines += ["Checks:"] * bool(c) + [f"  {x['check']}: {x['why']}" for x in res["checks"]]
    lines += ["Checked more widely because:"] * bool(res["widened"]) + [f"  {x}" for x in res["widened"][:10]]
    lines += [f"Conflict: #{x['task']} with {x['with']}, in {', '.join(x['paths'][:5])}" for x in res["conflicts"]]
    lines += [f"In a later batch: {numbers(p['later'])} (a batch holds {p['size']})"] * bool(p["later"])
    lines += [f"Waiting: #{x['task']}, {x['why']}" for x in res["waiting"]]
    lines += ["An earlier push was never confirmed. `box team merge check` looks at the remote first."] * bool(res["unconfirmed"])
    lines += [f"Landing is off for {target} in this project: `box team merge check` only tests."] * (not res["land"])
    ctx.out(res, "\n".join(lines))
    return 0


def _work(a, ctx, publish):
    m, target = _open(a, ctx)
    w, stopped = Work(ctx, m, target, a.budget), ""
    known(a, ctx, w.where)
    w.tip = m.fetch(target)
    w.read_map(publish)              # a project that didn't opt in never sees a claim
    with w.claimed():
        try:
            w.go(publish, a.ids)
        except (Stop, GitError) as e:
            stopped = str(e)
    res = w.report(stopped)
    lines = [f"Landed on {target}: {numbers(r['tasks'])} as {r['commit'][:12]}" for r in res["landed"]]
    lines += [f"Passed together: {numbers(r['tasks'])} ({', '.join(r['checks'])}). Nothing was pushed." for r in res["passed"]]
    for b in res["back"]:
        lines.append(f"Back to its builder: #{b['task']}, {b['why']}")
        lines += [f"  Command: {b.get('command')}"] * bool(b.get("command")) + ["  " + ln for ln in b.get("output", "").splitlines()[-8:]]
    lines += res["notes"] + [f"Stopped: {stopped}."] * bool(stopped)
    lines += [f"Waiting: #{x['task']}, {x['why']}" for x in res["waiting"]]
    lines += [f"Full output of the checks: {w.dir}"] * bool(w.spent)
    ctx.out(res, "\n".join(lines) or f"Nothing is waiting to go into {target}.")
    return 0 if res["ok"] else 1


def cmd_check(a, ctx):
    return focused(a, ctx) if a.focused else _work(a, ctx, False)


def cmd_land(a, ctx):
    return _work(a, ctx, True)


def focused(a, ctx):
    """A worker's own quick check: what its paths need and the first checks, without the suite every change has to pass. It says
    nothing to the board and is no permission to land."""
    m, target = _open(a, ctx)
    w = Work(ctx, m, target, 100)
    known(a, ctx, w.where)
    m.sweep()
    w.tip = m.fetch(target)
    w.conf, state = opted_in(m, w.tip), ctx.state()
    p = arrange(state, m, w.conf, w.where, w.tip, a.ids)
    if missing := [x for x in p["waiting"] if x["task"] in a.ids]:
        raise Stop(f"#{missing[0]['task']} can't be checked: {missing[0]['why']}")
    c, clashes, _ = w.candidate(w.tip, [i for g in p["batch"] for i in g], p["needs"], state)
    if clashes or not c:
        raise Stop(f"#{clashes[0][0]} conflicts in {', '.join(say(f, 80) for f in clashes[0][1][:5])}" if clashes else "nothing to check")
    sel = w.selection(c, state)
    names = sel["checks"] if sel["wide"] else [n for n in sel["checks"] if n not in w.conf["required"] or n in w.conf["first"]
                                              or any(n in need and rx.fullmatch(f) for _, rx, need in w.conf["paths"]
                                                     for f, _ in m.changes(c["base"], c["commit"]))]
    rows = []
    with w.folder():
        copy = w.copy(c["commit"]) if names else None
        for n in names:
            r = w.one(n, copy, c["commit"])
            rows.append({x: r[x] for x in ("check", "outcome", "why", "code", "secs")}
                        | ({} if r["outcome"] == "passed" else {"output": tail(r["log"], (copy[0], w.dir))}))
    ok = all(r["outcome"] == "passed" for r in rows)
    ctx.out({"ok": ok, "target": target, "commit": c["commit"], "checks": rows, "widened": [say(x) for x in sel["wide"]], "logs": w.dir},
            "\n".join([*(f"{r['check']}: {r['outcome']}" + (f", {r['why']}" if r["why"] else "") for r in rows),
                       "" if rows else "No path of this change has a check of its own.",
                       "Before landing, everything required still runs on the changes together."]).strip())
    return 0 if ok else 1


def cmd_status(a, ctx):
    """The queue as the board has it. Asks no remote."""
    state = ctx.state()
    q, now = queue(state), time.time()
    rows = [{**{n: e[n] for n in ("task", "repo", "target", "commit", "state", "why", "ts")}, "title": say((state["tasks"].get(i) or {}).get("title"), 100),
             "landed": e.get("landed", ""), "why": e["why"] or (not_ready(state, e) if e["state"] == WAITING else "")}
            for i, e in sorted(q["entries"].items()) if not a.ids or i in a.ids]
    c = q["counts"]
    counts = {"runs": c["runs"], "landed": c["landed"], "batches": c["batches"], "reused": c["reused"], "runs_avoided": max(0, c["landed"] - c["runs"]),
              "recovery_runs": c["extra_runs"], "recovery_secs": round(c["extra_secs"]),
              "wait_average_secs": round(c["waited"] / c["landed"]) if c["landed"] else 0, "wait_longest_secs": round(c["waited_most"])}
    claims = [{"where": w, "by": x["by"], "since": x["since"]} for w, x in q["claims"].items() if _live(x, now)]
    words = {WAITING: "waiting", PUSHING: "being pushed", HOSTED: "in the host's queue", LANDED: "landed", BACK: "back to its builder"}
    lines = [f"{say(x['by'])} is merging into {x['where'].split(' ')[-1]}, for {int(now - x['since']) // 60} min" for x in claims]
    lines += [f"#{r['task']} {r['title']}: {words[r['state']]}" + (f", {say(r['why'])}" if r["why"] else "") for r in rows
              if r["state"] != LANDED or a.ids]
    lines = lines or ["Nothing is in the merge queue."]
    if c["runs"]:
        lines.append(f"This team so far: {c['landed']} landed, with {c['runs']} test runs ({counts['runs_avoided']} fewer than one each), "
                     f"{c['extra_runs']} of them to find out what failed. A change waited {counts['wait_average_secs'] // 60} min on average.")
    ctx.out({"ok": True, "entries": rows, "claims": claims, "runs": q["runs"][-20:], "counts": counts}, "\n".join(lines))
    return 0


OPS = {"submit": cmd_submit, "withdraw": cmd_withdraw, "preview": cmd_preview, "check": cmd_check, "land": cmd_land, "status": cmd_status}
