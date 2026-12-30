"""An opt-in merge queue (#315): reviewed changes are put together, checked once and landed.

A part of `box team` (lib/sbteam.py lists them); the contract between the parts is docs/team-work.md, how the queue works
docs/team-merge.md. What it adds to the folded board: state["merge"] (queue() below). Which checks a change needs, and
running them, is lib/sbteamchecks.py. Stdlib only, runs as the calling user, and never imports sbteam: run() gets a Context.

Everything happens in a private bare copy of the repository in this account's own folder, so no checkout of a person is
ever touched. Every command starts from the remote and the board as they are, runs all checks a candidate needs right then, and
starts over when anything moved. No good result is ever kept, only what must not be forgotten: failures and pushes."""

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
import urllib.parse

import sbcommon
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
WAITING, PUSHING, LANDED, BACK = "queued", "pushing", "landed", "back"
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
    """The folded queue: entries (task id: its place), claims (who merges into a target now), pushes (by push_of), runs
    (the last candidates and how they went), revisions (every commit a task ever published), failed (by repository and
    tree: the checks that failed on these files), broken (by repository
    and tree: the checks a target failed with these files itself, "now" while it still does) and counts."""
    return state.setdefault("merge", {"entries": {}, "claims": {}, "pushes": {}, "runs": [], "revisions": {}, "failed": {}, "broken": {}, "counts": {
        "runs": 0, "split_runs": 0, "split_secs": 0, "landed": 0, "batches": 0, "waited": 0, "waited_most": 0}})


def place(repo, target):
    return f"{repo} {target}"


def _sha(x):
    return isinstance(x, str) and bool(SHA.fullmatch(x))


def _id(x):
    return type(x) is int and x > 0


def _members(v):
    """[[task, commit, test commit or "", submission], ...]: exactly what was judged. A task submitted anew is another member."""
    if isinstance(v, list) and v and all(isinstance(m, list) and len(m) == 4 and _id(m[0]) and _sha(m[1])
                                         and (m[2] == "" or _sha(m[2])) and _id(m[3]) for m in v) and len({m[0] for m in v}) == len(v):
        return v
    return None


def push_of(ev):
    """What a push is known by. The same commit can go to one target twice, for other submissions."""
    return json.dumps([ev["repo"], ev["target"], ev["commit"], ev["members"]])


def member(e):
    return [e["task"], e["commit"], e["test"], e["seq"]]


NEEDS = {"submit": ("task", "place", "commit"), "withdraw": ("task",), "claim": ("place", "run"), "renew": ("place", "run"),
         "free": ("place", "run"), "result": ("place", "run", "tasks"), "back": ("place", "run", "members"),
         "broken": ("place", "run", "tree", "check"), "mended": ("place", "run", "tree", "check"),
         "tried": ("place", "run", "tree", "check", "outcome"),
         "push": ("place", "run", "commit", "base", "members"), "refused": ("place", "run", "commit", "members"),
         "landed": ("place", "run", "commit", "members")}


def _whole(ev):
    """Is this event one this version understands, with every field it needs?"""
    ok = {"task": lambda: _id(ev.get("task")), "commit": lambda: _sha(ev.get("commit")), "base": lambda: _sha(ev.get("base")),
          "run": lambda: isinstance(ev.get("run"), str) and RUN.fullmatch(ev["run"]),
          "members": lambda: _members(ev.get("members")),
          "tree": lambda: _sha(ev.get("tree")),
          "check": lambda: isinstance(ev.get("check"), str) and checks.NAME.fullmatch(ev["check"]),
          "outcome": lambda: ev.get("outcome") in ("passed", "failed"),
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


def _time(v):
    """A time on the board. Anybody can write one no clock ever shows, or one Python can't calculate with."""
    return type(v) in (int, float) and 0 <= v < 2**53


def fold(state, ev):
    """Apply one event to the board's state. A line somebody wrote by hand has to pass the same questions as a command."""
    q = queue(state)
    entries, t, ts = q["entries"], ev.get("type"), ev.get("ts")
    i = ev["task"] if _id(ev.get("task")) else 0
    k, e = state["tasks"].get(i), entries.get(i)
    if t == "attempt" and k and _sha(ev.get("commit")):      # only what the attempts themselves took
        for a in k.get("attempts") or ():
            if isinstance(a, dict) and (a.get("commit") == ev["commit"] or ev["commit"] in (a.get("late") or ())):
                q["revisions"].setdefault(i, {})[ev["commit"]] = a.get("stage")
    if t == "blocked" and e and e["state"] == BACK:
        e["told"] = True
    if t != "merge" or not _whole(ev) or not _time(ts):
        return
    if _refusal(state, ev, ts):
        if ev["op"] == "landed":
            for m in ev["members"]:
                if (e := entries.get(m[0])) and member(e) == m and e["state"] != LANDED:
                    e["said"] = ev["commit"]
        return
    op, where, c = ev["op"], place(ev.get("repo"), ev.get("target")), q["counts"]
    if op == "submit":
        if e and e["state"] == BACK and k["state"] == "blocked":
            k["state"] = "claimed" if k.get("owner") else "open"
        entries[i] = {"task": i, "repo": ev["repo"], "target": ev["target"], "commit": ev["commit"], "test": ev.get("test") or "",
                      "state": WAITING, "why": "", "ts": ts, "seq": ev["id"], "said": ""}
        return
    if op == "withdraw":
        del entries[i]
        return
    if op == "claim":
        q["claims"][where] = {"run": ev["run"], "by": ev.get("by"), "since": ts, "until": ts + LEASE}
        return
    if op == "free":
        q["claims"].pop(where, None)
        return
    q["claims"][where]["until"] = max(q["claims"][where]["until"], ts + LEASE)
    here = lambda m: (e if (e := entries.get(m[0])) and member(e) == m and place(e["repo"], e["target"]) == where else None)  # noqa: E731
    if op == "result":
        c["runs"] += 1
        if ev.get("split") is True:
            c["split_runs"] += 1
            c["split_secs"] += _number(ev.get("secs"))
        why = _text(ev.get("why"))
        q["runs"].append({"id": ev["id"], "tasks": ev["tasks"], "outcome": _text(ev.get("outcome"), 20), "why": why,
                          "check": _text(ev.get("check"), 40), "commit": _text(ev.get("commit"), 64), "ts": ts,
                          "tries": ev["tries"][:4] if isinstance(ev.get("tries"), list) else []})
        del q["runs"][:-50]
        for m in _members(ev.get("members")) or ():
            if (e := here(m)) and e["state"] == WAITING:
                e["why"] = "" if ev.get("outcome") == "passed" else why
    elif op == "tried":
        q["failed"].setdefault(f"{ev['repo']} {ev['tree']}", {}).setdefault(ev["check"], []).append([ev["outcome"], _text(ev.get("why"))])
    elif op == "broken":
        q["broken"].setdefault(f"{ev['repo']} {ev['tree']}", {})[ev["check"]] = {"target": ev["target"], "at": _text(ev.get("commit"), 64), "now": True, "why": _text(ev.get("why"))}
    elif op == "mended":
        if x := q["broken"].get(f"{ev['repo']} {ev['tree']}", {}).get(ev["check"]):
            x["now"] = False        # and it stays necessary for what is built on these files
    elif op == "back":
        here(ev["members"][0]).update(state=BACK, why=_text(ev.get("why")), kind=_text(ev.get("kind"), 20), check=_text(ev.get("check"), 40),
                                      out=_text(ev.get("out"), BOARD_OUTPUT), told=False)
    elif op == "push":
        q["pushes"][push_of(ev)] = {"repo": ev["repo"], "target": ev["target"], "commit": ev["commit"],
                                                  "members": ev["members"], "state": "sent"}
        for m in ev["members"]:
            if entries[m[0]]["state"] == WAITING:
                entries[m[0]]["state"] = PUSHING
    elif op == "refused":
        p = q["pushes"][push_of(ev)]
        p["state"] = "refused"
        for m in p["members"]:
            if (e := here(m)) and e["state"] == PUSHING:
                e.update(state=WAITING, why=_text(ev.get("why")))
    elif op == "landed":
        new = 0
        for m in ev["members"]:
            if (e := here(m)) and e["state"] != LANDED:
                k = state["tasks"].get(m[0])
                if k and k["state"] != "done" and (why := not_ready(state, e)):
                    e.update(state=BACK, kind="outdated", check="", out="", told=False, said="", landed=ev["commit"],
                             why=f"this landed as {ev['commit'][:12]}, but {why}")
                    continue
                e.update(state=LANDED, why="", landed=ev["commit"], said="")
                new += 1
                waited = max(0, ts - e["ts"])
                c["waited"] += waited
                c["waited_most"] = max(c["waited_most"], waited)
                if k and k["state"] != "done":      # here and nowhere else a queued task is finished
                    k.update(state="done", accepted=ev["commit"], last=ts, result=f"Landed on {ev['target']} as {ev['commit'][:12]}")
        c["landed"] += new
        c["batches"] += bool(new)
        q["pushes"][push_of(ev)]["state"] = "landed"


# ---------- what this account saw on the remote ----------
# The board can't prove a landing: every teammate can write any line on it. So each account looks for itself, and keeps what it saw.

def _seen_file():
    return os.path.join(os.path.expanduser("~"), ".sharedbox", "team", "landed.json")


def _landing(repo, target, commit, members):
    return checks._sum([repo, target, commit, members])


_KEPT = [None, frozenset()]


def _seen():
    path = _seen_file()
    try:
        st = os.stat(path)
        stamp = path, st.st_ino, st.st_mtime_ns, st.st_size
        if _KEPT[0] != stamp:
            with open(path) as f:
                rows = json.load(f)
            _KEPT[:] = stamp, frozenset(x for x in rows if isinstance(x, str)) if isinstance(rows, list) else frozenset()
        return _KEPT[1]
    except (OSError, ValueError):
        return frozenset()


def saw(repo, target, commit, members):
    """Remember that every one of these commits is on the target of the real remote. Only for who has just looked."""
    path, key = _seen_file(), _landing(repo, target, commit, members)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with os.fdopen(sbcommon.open_lock(path + ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            with open(path) as old:
                rows = [x for x in json.load(old) if isinstance(x, str) and x != key]
        except (OSError, ValueError, TypeError):
            rows = []
        with open(path + ".new", "w") as new:
            json.dump([*rows[-9999:], key], new)
        os.replace(path + ".new", path)


def landed(ev):
    """The tasks an event says it finished by landing them. finished() are those it did."""
    return [m[0] for m in ev["members"]] if ev.get("type") == "merge" and ev.get("op") == "landed" and _whole(ev) else []


def confirmed(ev):
    return bool(landed(ev)) and _landing(ev["repo"], ev["target"], ev["commit"], ev["members"]) in _seen()


def finished(ev):
    """The tasks of a landing this account has seen on the remote."""
    return landed(ev) if confirmed(ev) else []


def note(ev):
    """What to add to an event that says something landed while this account hasn't seen that."""
    return " (not confirmed on the remote)" if landed(ev) and not confirmed(ev) else ""


_NOT_THERE = set()


def confirm(tdir, events):
    """Look up landings in the team's own repository, which is a folder on this machine. Others: `box team merge status`."""
    repo, name = os.path.join(tdir, "repo.git"), f"team:{os.path.basename(os.path.normpath(tdir))}"
    rows = [ev for ev in events if ev.get("op") == "landed" and ev.get("repo") == name and landed(ev) and not confirmed(ev)][-20:]
    if not rows or os.geteuid() == 0 or os.path.islink(repo):
        return
    env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"}

    def git(*args):       # teammates can write the files git keeps to be faster, so it reads the commits themselves
        r = subprocess.run(["git", "--git-dir", repo, "-c", f"safe.directory={os.path.realpath(repo)}", "-c", "core.commitGraph=false", *args],
                           env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
        return r.stdout.strip() if not r.returncode else None
    for ev in rows:
        try:
            tip = git("rev-parse", "-q", "--verify", f"refs/heads/{ev['target']}^{{commit}}")
            key = tip, _landing(ev["repo"], ev["target"], ev["commit"], ev["members"])
            if not tip or key in _NOT_THERE:
                continue
            if all(git("merge-base", "--is-ancestor", c, tip) is not None for c in _pins(ev["commit"], ev["members"])):
                saw(ev["repo"], ev["target"], ev["commit"], ev["members"])
            else:
                _NOT_THERE.add(key)
        except (OSError, subprocess.TimeoutExpired):
            return


def _pins(commit, members):
    """Every revision a landing is about."""
    return list(dict.fromkeys([commit, *(c for m in members for c in m[1:3] if c)]))


# ---------- may it go in ----------

def published(k):
    return sbteamattempt.published(k) or "", sbteamattempt.published(k, "test") or ""


def not_ready(state, e):
    """Why a queued change may not be merged now, or ""."""
    k = state["tasks"].get(e["task"])
    if not k:
        return "the task isn't on the board"
    if k["state"] == "done":
        return "the task is done already"
    build, test = published(k)
    if not build:
        return "its build isn't published"
    if build != e["commit"]:
        return "a newer commit was published: submit it again"
    if test != e["test"]:
        return "its independent tests changed: submit it again"
    return unjudged(k)


def unjudged(k):
    """Why what a task published isn't complete and let through by its review, or ""."""
    tests = sbteamattempt.current(k, "test")
    if isinstance(tests, dict) and tests.get("state") not in ("published", "accepted", "superseded"):
        return "somebody writes independent tests for it, and they aren't published"
    said = sbteamreview.verdict(k, *published(k))
    return "" if said in ("passed", "not-needed") else "its review failed" if said == "failed" else "its review isn't finished"


def waits(state, k):
    """(ids of unfinished tasks it waits for, other reasons why it can't go in). The locks of whoever built it don't count."""
    own = {k.get("owner"), *(a.get("who") for a in k.get("attempts") or () if isinstance(a, dict))}
    locks = {p: x for p, x in state["locks"].items() if x.get("by") not in own}
    rows = sbteamplan.blockers({**state, "locks": locks}, k)
    ids = {w["task"] for w in rows if w.get("task") in state["tasks"] and w["task"] != k["id"]}
    return ids, [_text(w.get("why")) or "it waits for something" for w in rows if w.get("task") not in state["tasks"]]


def prerequisites(state, k):
    """Every task this one builds on by its plan, finished ones too."""
    plan, tasks = plan_of(k), state["tasks"]
    need = set(x for x in plan.get("requires") or () if isinstance(x, str)) if isinstance(plan.get("requires"), (list, tuple)) else set()
    ids = {i for i in ids_in(plan.get("needs")) if i in tasks}
    for i, other in tasks.items() if need else ():
        has = plan_of(other).get("provides")
        if isinstance(has, (list, tuple)) and need & {x for x in has if isinstance(x, str)}:
            ids.add(i)
    return ids - {k["id"]}


def cancelled(k):
    return (k.get("resolution") or {}).get("resolution") == "cancelled"


def revisions(state, i):
    """{commit: stage} of everything a task ever published, returned and replaced work included. A cancelled one stands for
    nothing any more."""
    q, k = queue(state), state["tasks"].get(i) or {}
    if cancelled(k):
        return {}
    out = dict(q["revisions"].get(i, {}))
    out.update({a["commit"]: a.get("stage") for a in k.get("attempts") or () if isinstance(a, dict) and _sha(a.get("commit"))})
    if e := q["entries"].get(i):
        out.update({e["commit"]: "build"} | ({e["test"]: "test"} if e["test"] else {}))
    return out


def strangers(state, ids, included):
    """Tasks whose work is among these commits though they aren't part of it. What lands is only what its own tasks stand for."""
    return [i for i in sorted(state["tasks"]) if i not in ids and revisions(state, i).keys() & included]


def ground(state, members):
    """What the plans say these changes rest on, as text: the same text later means that nothing changed."""
    rows = [[plan_of(k), sorted(prerequisites(state, k)), sorted(waits(state, k)[0]), waits(state, k)[1]]
            for m in members if (k := state["tasks"].get(m[0]))]
    return json.dumps(rows, sort_keys=True, default=str)


def altered(state, members, where):
    """Why these submissions aren't what was judged any more, or ""."""
    for m in members:
        e = queue(state)["entries"].get(m[0])
        if not e or member(e) != m or place(e["repo"], e["target"]) != where or e["state"] not in (WAITING, LANDED):
            return f"task #{m[0]} changed while it was being checked"
        # Landed already: a line that was wrong when it was written can have come true with this very push.
        if e["state"] == WAITING and (why := not_ready(state, e)):
            return f"task #{m[0]} changed while it was being checked: {why}"
    return ""


def overtaken(state, members, where, judged):
    """Why these submissions, or what they were judged on, aren't so any more, or "". Asked before every push and every report."""
    included, before, files, under, green, hold = judged
    if why := altered(state, members, where):
        return why
    if other := strangers(state, {m[0] for m in members}, included):
        return f"the work of task {numbers(other[:3])} came to be in what was checked, and {'it isn' if len(other) == 1 else 'they aren'}'t part of it"
    if green is not None and (hold and queue(state)["failed"].get(files) or queue(state)["failed"].get(files, {}).keys() - green):
        return f"the files of {numbers(m[0] for m in members)} failed a check somewhere else while they were being checked"
    if green is not None and (new := queue(state)["broken"].get(under, {}).keys() - green):
        return f"the target turned out to fail the check {min(new)} itself while {numbers(m[0] for m in members)} were being checked"
    if ground(state, members) != before:
        return f"what {numbers(m[0] for m in members)} build on changed while it was being checked"
    return ""


def under_way(state, i):
    """The push a task is part of that nobody has heard the end of, or None."""
    return next((p for p in queue(state)["pushes"].values() if p["state"] == "sent" and i in [m[0] for m in p["members"]]), None)


# Candidates this very process built and saw pass: {commit: (commits it brings, the ground() it was judged on, its files as `failed`
# knows them, those of its base as `broken` does, the checks that passed (None: it isn't
# about landing), does a failure hold)}. A push of any other is refused.
JUDGED = {}


def check(state, ev):
    """Why this event may not be added now (asked under the board's lock), or None. A `done` is asked about in the replay too."""
    t, i = ev.get("type"), ev["task"] if _id(ev.get("task")) else 0
    if t == "done" and (e := queue(state)["entries"].get(i)) and e["state"] in (WAITING, PUSHING):
        return (f"task #{i} is in the merge queue and is done once its change is on {e['target']}. To finish or cancel it another way, take "
                f"it out first: box team merge withdraw {i}")
    # From here on the push can't be taken back, so what it rests on stays as it was. Saying that a worker is alive or that the
    # result is good changes nothing.
    if t in ("attempt", "review", "update", "done") and (p := under_way(state, i)) \
            and not (t == "attempt" and (ev.get("op") in ("accept", "renew") or ev.get("late"))):
        return (f"task #{i} is part of a push to {p['target']} that is under way. Try again when it has ended; if it was interrupted, "
                f"`box team merge check --target {p['target']}` finds out how it ended")
    if "judged" in ev:       # said about one submission: asked again here, because another can have come since
        e, k = queue(state)["entries"].get(i), state["tasks"].get(i)
        if not e or e["state"] != BACK or member(e) != ev["judged"] or t == "attempt" and published(k) != (e["commit"], e["test"]):
            return f"task #{i} was submitted anew or taken out meanwhile"
    if ev.get("type") != "merge":
        return None
    if not _whole(ev):
        return "the merge queue doesn't know this event"
    if why := _refusal(state, ev, time.time()):
        return why
    if ev["op"] == "push":
        judged = JUDGED.get(ev["commit"])
        if not judged:
            return "only the run that built and checked a candidate may push it"
        return overtaken(state, ev["members"], place(ev["repo"], ev["target"]), judged) or None
    return None


def _refusal(state, ev, now):
    """Why an event doesn't count, live and when the board is read again."""
    q, op = queue(state), ev["op"]
    entries, e = q["entries"], q["entries"].get(ev.get("task")) if _id(ev.get("task")) else None
    if op == "submit":
        if ev["task"] not in state["tasks"]:
            return f"no task #{ev['task']}"
        if ev.get("test") and not _sha(ev["test"]):
            return "the merge queue doesn't know this event"
        if e and e["state"] == LANDED:
            return f"task #{ev['task']} already landed on {e['target']}"
        if e and e["state"] == PUSHING:
            return f"task #{ev['task']} is landing right now"
        same = ("repo", "target", "commit", "test")
        if e and e["state"] == WAITING and [e[n] for n in same] == [ev.get(n) or "" for n in same]:
            return f"task #{ev['task']} is already in the queue with this commit"
        why = not_ready(state, {"task": ev["task"], "commit": ev["commit"], "test": ev.get("test") or ""})
        return f"task #{ev['task']} can't be queued: {why}" if why else None
    if op == "withdraw":
        if not e:
            return f"task #{ev['task']} isn't in the queue"
        if e["state"] == LANDED:
            return f"task #{ev['task']} already landed"
        if e["state"] == PUSHING:
            return f"task #{ev['task']} is being pushed (`box team merge check` finds out how that ended)"
        return None
    where = place(ev["repo"], ev["target"])
    cur = q["claims"].get(where)
    live = _live(cur, now)
    if op == "claim":
        if live and cur["run"] != ev["run"]:
            return (f"{cur['by']} is merging into {ev['target']} (for {int(now - cur['since']) // 60} min now): "
                    "wait until that's finished, then ask again")
        return None
    if op == "free" and not cur:
        return None
    if not live or cur["run"] != ev["run"] or cur["by"] != ev.get("by"):
        return f"merging into {ev['target']} {LOST}"
    p = q["pushes"].get(push_of(ev)) if op in ("refused", "landed") else None
    if op == "push":
        if why := altered(state, ev["members"], where):
            return why
    elif op == "back":
        m = ev["members"][0]
        if not (e := entries.get(m[0])) or member(e) != m or place(e["repo"], e["target"]) != where or e["state"] != WAITING:
            return f"task #{m[0]} was submitted anew or taken out while it was being checked"
    elif op in ("refused", "landed") and not p:
        return "nothing like this was pushed"
    elif op == "refused" and p["state"] != "sent":
        return "how that push ended is known already"
    elif op == "landed":
        if p["state"] == "landed":
            return "that landing is on the board already"
        if not confirmed(ev):
            return f"nobody here has seen that on {ev['target']} of the real remote"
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

IN_USE = "somebody works in that repository, and landing there could change their files. A merge queue needs one nobody works in"


def _local(url, ctx):
    """The folder an address on this machine stands for, or ""."""
    if url.startswith("file://"):
        host, slash, path = url[7:].partition("/")
        if host not in ("", "localhost") or not slash:
            raise Stop("that isn't a repository on this machine")
        url = "/" + urllib.parse.unquote(path)
        if not url.isprintable():
            raise Stop("that isn't a repository")
    elif "://" in url or not os.path.isdir(url):
        return ""
    if not os.path.isdir(url):
        raise Stop("no repository there")
    return os.path.realpath(url)


def _ask(folder, ctx, *args):
    """What a repository on this machine says about itself. Git refuses one that belongs to somebody else, root's team one aside."""
    trust = []
    with contextlib.suppress(OSError):
        if folder == os.path.realpath(ctx.repo) and os.lstat(ctx.repo).st_uid == 0:
            trust = ["-c", f"safe.directory={folder}"]
    env = {**checks.environment(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
    r = subprocess.run(["git", "-C", folder, *trust, *args], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
    return r.stdout.strip() if not r.returncode else ""


def _bare(folder, ctx):
    """True for a repository nobody works in, False for a checkout or a repository that has one. Raises Stop for no repository."""
    said = _ask(folder, ctx, "rev-parse", "--is-bare-repository", "--absolute-git-dir").splitlines()
    if len(said) != 2:
        raise Stop("no repository there, or one of somebody else")
    if said[0] != "true":
        return False
    if os.path.realpath(said[1]) != folder:
        raise Stop("that folder is only a part of a repository")
    trees = os.path.join(folder, "worktrees")
    if _ask(folder, ctx, "config", "--get", "core.worktree") or os.path.isdir(trees) and os.listdir(trees):
        raise Stop(IN_USE)
    return True


def _one_way(folder, url):
    """A checkout stands for one repository only if it fetches from and pushes to the very same address."""
    def ask(*args):
        r = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, env=checks.environment(), stdin=subprocess.DEVNULL)
        return r.stdout.splitlines() if not r.returncode else []
    elsewhere = [x.split(" ", 1)[-1] for x in ask("config", "--get-regexp", r"^(remote\.pushdefault|branch\..*\.pushremote)$")]
    if ask("remote", "get-url", "--all", "origin") != [url] or ask("remote", "get-url", "--push", "--all", "origin") != [url] \
            or any(x != "origin" for x in elsewhere):
        raise Stop("that folder fetches from one address and pushes to another, or its git settings rewrite them. Say which one is "
                   "meant: --repo ADDRESS")


def where_is(asked, ctx):
    """(the one address everything is fetched from and pushed to, the name the board knows it by). Default: the team's own
    repository. A checkout stands for where it is pushed to; nothing is ever pushed into a repository somebody works in."""
    url = asked or ctx.repo
    if url.startswith("-") or not url.isprintable():
        raise Stop("that isn't a repository")
    folder = _local(url, ctx)
    if folder and not _bare(folder, ctx):
        here, url = folder, _ask(folder, ctx, "config", "--get", "remote.origin.url")
        raw = url
        if not url or url.startswith("-") or not url.isprintable():
            raise Stop("that folder has no remote called origin, and a merge queue needs one")
        if "://" not in url and os.path.isdir(os.path.join(folder, url)):
            url = os.path.join(folder, url)
        _one_way(here, raw)
        folder = _local(url, ctx)
        if folder and not _bare(folder, ctx):
            raise Stop(IN_USE)
    if folder:
        if folder == os.path.realpath(ctx.repo):
            return folder, f"team:{ctx.name}"
        return folder, "local-" + hashlib.sha256(os.fsencode(folder)).hexdigest()[:12]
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


# Every file exactly as it is stored, whatever .gitattributes or this account's settings say: what is tested is what lands.
AS_STORED = "* -text !eol -crlf -ident -filter !working-tree-encoding\n"
# What a connection needs of the account's own git settings. Nothing else is taken over: some settings send a push elsewhere.
CONNECT = r"^(credential\..*|http\..*|core\.sshcommand)$"


class Mirror:
    """This account's own bare copy of a repository. Its configuration and hooks are nobody else's."""

    def __init__(self, ctx, url, key):
        self.ctx, self.url, self.key = ctx, url, key
        self.home = self.place(ctx, key)
        self.git_dir, self.runs = os.path.join(self.home, "repo.git"), os.path.join(self.home, "runs")
        os.makedirs(self.runs, mode=0o700, exist_ok=True)
        self.global_conf = os.path.join(self.home, "gitconfig")
        self.names = os.path.join(self.home, "names.git")       # reads .gitattributes without the rule above
        with self.locked():
            self._write_conf()
            for d in (self.git_dir, self.names):
                if not os.path.exists(os.path.join(d, "HEAD")):
                    self.git("init", "-q", "--bare", d, bare=False)
            os.makedirs(os.path.join(self.git_dir, "info"), exist_ok=True)
            self.put(os.path.join(self.git_dir, "info", "attributes"), AS_STORED)
            self.put(os.path.join(self.home, "address"), url)

    @staticmethod
    def place(ctx, key):
        return ctx.private("merge", hashlib.sha256(key.encode()).hexdigest()[:16])

    @staticmethod
    def put(path, text):
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)

    def _write_conf(self):
        """For what talks to the remote: how this account signs in and connects, and leave to read the team's repository. Git
        asks for that leave because hooks of a stranger's repository run as whoever pushes; root's is safe (lock_repo in sbteam),
        one of anybody else is refused as usual."""
        quote = lambda v: '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'  # noqa: E731
        text = ""
        for level in ("--system", "--global"):
            for row in self.settings(level, "--get-regexp", CONNECT):
                key, _, value = row.partition("\n")
                section, _, rest = key.partition(".")
                sub, _, name = rest.rpartition(".")
                if not name.lower().endswith("extraheader"):       # may hold a sign-in: not for another file
                    text += f"[{section}" + (f" {quote(sub)}" if sub else "") + f"]\n\t{name} = {quote(value)}\n"
        with contextlib.suppress(OSError):
            st = os.lstat(self.ctx.repo)
            if st.st_uid == 0 and stat.S_ISDIR(st.st_mode):
                text += f"[safe]\n\tdirectory = {quote(os.path.realpath(self.ctx.repo))}\n"
        self.put(self.global_conf, text)

    def settings(self, level, *args):
        """Values from the account's or the machine's own git settings."""
        env = checks.environment()
        if os.environ.get("GIT_CONFIG_GLOBAL"):
            env["GIT_CONFIG_GLOBAL"] = os.environ["GIT_CONFIG_GLOBAL"]
        r = subprocess.run(["git", "config", level, "--includes", "-z", *args], env=env, capture_output=True, stdin=subprocess.DEVNULL, cwd="/")
        return [x for x in r.stdout.decode("utf-8", "surrogateescape").split("\0") if x] if not r.returncode else []

    @contextlib.contextmanager
    def locked(self):
        """One at a time for this account's commands: two fetches into one copy fail on each other's locks."""
        with open(os.path.join(self.home, "lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def git(self, *args, net=False, ok=(0,), data=None, env=None, bare=True, raw=False, timeout=900):
        """Run git in the copy, the same for every account. net: with what the account needs to reach the remote. Hooks never run."""
        e = checks.environment()
        e.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file:git:http:https:ssh", GIT_NO_LAZY_FETCH="1",
                 GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1", SSH_ASKPASS_REQUIRE="never",
                 GIT_CONFIG_GLOBAL=self.global_conf if net else os.devnull, **(env or {}))
        if net and os.environ.get("GIT_SSH_COMMAND"):
            e["GIT_SSH_COMMAND"] = os.environ["GIT_SSH_COMMAND"]
        cmd = ["git", *(["--git-dir", self.git_dir] if bare else []), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "commit.gpgSign=false", "-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false", "-c",
               "core.quotePath=false", "-c", "submodule.recurse=false", "-c", "core.attributesFile=/dev/null", "-c",
               "core.excludesFile=/dev/null", "-c", "http.followRedirects=false", *args]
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
        """The commit the target is at on the real remote, now. "" when it has no such branch."""
        with self.locked():
            self.git("fetch", "-q", "--prune", "--no-tags", "--no-write-fetch-head", self.url, "+refs/heads/*:refs/remote/*", net=True)
            if self.url != os.path.realpath(self.ctx.repo) and os.path.isdir(self.ctx.repo):    # where teammates' branches may be instead
                with contextlib.suppress(GitError):
                    self.git("fetch", "-q", "--prune", "--no-tags", "--no-write-fetch-head", self.ctx.repo,
                             "+refs/heads/*:refs/team/*", net=True)
        code, tip = self.git("rev-parse", "-q", "--verify", f"refs/remote/{target}^{{commit}}", ok=(0, 1, 128))
        return tip if not code else ""

    def tip(self, target):
        if tip := self.fetch(target):
            return tip
        raise Stop(f"the repository has no branch {target}")

    def filtered(self, rev):
        """A file whose stored form isn't what people work with (a filter such as Git LFS), or "". Such a project can't be tested
        as it is stored, and testing something else than what lands is worth nothing."""
        names = self.git("ls-tree", "-r", "-z", "--name-only", rev, raw=True)
        if not any(n == b".gitattributes" or n.endswith(b"/.gitattributes") for n in names.split(b"\0")):
            return ""
        out = self.git("--git-dir", self.names, "--attr-source", rev, "check-attr", "-z", "--stdin", "filter", bare=False, raw=True, data=names,
                       env={"GIT_OBJECT_DIRECTORY": os.path.join(self.git_dir, "objects")}).split(b"\0")
        return next((p.decode("utf-8", "replace") for p, v in zip(out[::3], out[2::3]) if v not in (b"unspecified", b"unset")), "")

    def default_target(self):
        out = self.git("ls-remote", "--symref", self.url, "HEAD", net=True)
        m = re.match(r"ref: refs/heads/(\S+)\s", out)
        return m[1] if m and checks.BRANCH.fullmatch(m[1]) and "\n" in out else "main"

    def has(self, sha):
        return self.git("cat-file", "-e", f"{sha}^{{commit}}", ok=(0, 1, 128))[0] == 0

    def tree(self, sha):
        return self.git("rev-parse", f"{sha}^{{tree}}")

    def within(self, sha, tip):
        """Is this commit part of what `tip` holds?"""
        return self.has(sha) and self.git("merge-base", "--is-ancestor", sha, tip, ok=(0, 1))[0] == 0

    def new_commits(self, base, *shas):
        return set(self.git("rev-list", *shas, "--not", base).split())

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
        # New files stay where their builder put them. Git guesses that a folder was renamed from one file that looks like it.
        code, out = self.git("-c", "merge.directoryRenames=false", "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", head, sha, ok=(0, 1, 128), raw=True)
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
            return say((self.settings("--global", "--get", key) or [""])[0], 100) or default
        return ask("user.name", "box team"), ask("user.email", "team@localhost")

    def checkout(self, commit, tree):
        """A fresh working copy of a candidate. Returns git's own folder for it: later commands name it outright, because a
        check can rewrite the `.git` file in the working copy."""
        with self.locked():
            self.git("worktree", "add", "-q", "--detach", "--force", tree, commit)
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
        self.git("reset", "-q", "--hard", commit, env=env, bare=False)
        self.git("clean", "-q", "-ffd", env=env, bare=False)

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
    """What can go in now, in order: {"batch": ids that go together, "later": the rest, "waiting":
    [{"task", "why"}], "needs": {id: ids that must go before it}, "size": the batch limit}. Nothing in the order needs something
    after it, so the first part of it can always go in alone."""
    q, tasks = queue(state), state["tasks"]
    mine = {i: e for i, e in q["entries"].items() if place(e["repo"], e["target"]) == where and e["state"] == WAITING}
    waiting, needs = {}, {}
    history = {i: revisions(state, i) for i in tasks}
    for i, e in mine.items():
        k, pins = tasks.get(i), [c for c in (e["commit"], e["test"]) if c]
        why = not_ready(state, e)
        if not why and not all(m.has(c) for c in pins):
            why = "its commit isn't in the repository: push it"
        if not why:
            deps, more = waits(state, k)
            why = more[0] if more else ""
        if why:
            waiting[i] = why
            continue
        # What it needs has to be on the target by its commits, however that task was closed and whatever happened since.
        for n in prerequisites(state, k):
            if tasks[n]["state"] == "done":
                if cancelled(tasks[n]):
                    why = f"it needs task #{n}, which was cancelled: take that need out of its plan"
                elif not all(m.within(c, base) for c in published(tasks[n]) if c):
                    why = f"task #{n}, which it needs, isn't on the target"
        # A commit belongs to one task. Other tasks' work comes along only where the plan says so, and after that task.
        inside, declared, todo = m.new_commits(base, *pins), set(), [i]
        while todo:
            more = prerequisites(state, tasks[todo.pop()]) - declared
            declared |= more
            todo += more
        for o, all_ in history.items():
            if not (brings := all_.keys() & inside):
                continue
            if o == i:
                if any(stage != "test" and not m.within(c, e["commit"]) for c, stage in all_.items() if c in brings):
                    why = "its tests hold an older version of its build: bring them up to date and submit it again"
            elif brings & set(pins):
                why = (f"it has the same commit as task #{o}. Withdraw and cancel one of the two (box team attempt cancel), or publish it as "
                       "a commit of its own")
            elif o not in declared:
                why = (f"it holds the work of task #{o}. Say that it needs that one (box team update {i} --needs {o}), cancel task #{o}, or "
                       "publish it without that work")
            elif not all(any(n and m.within(c, n) for n in published(tasks[o])) for c in brings):
                why = f"it holds an older or returned version of task #{o}: bring it up to date and submit it again"
        if why:
            waiting[i] = why
        else:
            needs[i] = deps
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
    batch, later = [], []
    for group in sorted(together(order, needs), key=lambda g: min(rank(i) for i in g)):
        (batch if not batch or len(batch) + len(group) <= size else later).extend(group)
    return {"batch": batch, "later": later, "needs": needs, "size": size,
            "waiting": [{"task": i, "why": w} for i, w in sorted(waiting.items())]}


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


# ---------- one command's work ----------

class Work:
    """One coordinator's run for one repository and target."""

    def __init__(self, ctx, m, target, budget=None):
        self.ctx, self.m, self.target, self.asked_budget = ctx, m, target, budget
        self.where, self.run = place(m.key, target), secrets.token_hex(6)
        self.dir, self.lock, self.n = os.path.join(m.runs, self.run), None, 0
        self.spent = self.changes = 0
        self.landed, self.passed, self.back, self.notes = [], [], [], []
        self.sure = {}          # {commit: what a candidate was judged on} of those that passed
        self.plan, self.conf, self.tip, self.who = None, None, "", m.identity()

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

    def build(self, base, order, state):
        """The candidate: {"commit", "tree", "base", "order", "members"} or {"conflict": id, "files"}."""
        head, entries = base, queue(state)["entries"]
        for i in order:
            e = entries[i]
            for sha, what in ((e["commit"], "task"), (e["test"], "independent tests of task")):
                if not sha or self.m.within(sha, head):
                    continue
                new, files = self.m.merge(head, sha, f"Merge {what} {i} into {self.target}\n", self.who)
                if not new:
                    return {"conflict": i, "files": files}
                head = new
        return {"members": [member(entries[i]) for i in order], "commit": head, "tree": self.m.tree(head),
                "base": base, "order": order}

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

    def selection(self, c, state, also=()):
        """What this candidate needs: all that each change in it needs by itself, and what they come to together."""
        paths, wide = dict(self.m.changes(c["base"], c["commit"])), []
        for i, *pins, _ in c["members"]:
            plan, own = plan_of(state["tasks"][i]), {}
            for sha in filter(None, pins):
                fork = self.m.git("merge-base", c["base"], sha, ok=(0, 1))[1].split()
                own |= {p: kind for p, kind in self.m.changes(fork[0] if fork else c["base"], sha) if kind or p not in own}
            named = [p.rstrip("/") for p in plan.get("paths") or [] if isinstance(p, str) and p] if isinstance(plan.get("paths"), list) else []
            odd = next((p for p in own if named and not any(p == n or p.startswith(n + "/") or _fits(n, p) for n in named)), None)
            if odd:
                wide.append(f"task #{i} changes {odd}, which it didn't announce")
            if isinstance(plan.get("provides"), list) and plan["provides"]:
                wide.append(f"task #{i} provides {say(str(plan['provides'][0]), 60)} to other tasks")
            if not own:
                wide.append(f"task #{i} is on the target already, so nothing shows what it changed")
            paths |= {p: kind for p, kind in own.items() if kind or p not in paths}
        return checks.select(self.conf, sorted(paths.items()), wide, also)

    # -- checking --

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

    def ask(self, name, copy, commit, tree=""):
        """One check, and once more on the very same files when it fails: ("passed", "failed", "flaky" or "stopped", its runs).
        tree: the files a failure is written down for, before anything else happens."""
        runs = []
        while not runs or len(runs) == 1 and runs[0]["outcome"] == "failed":
            r = self.one(name, copy, commit)
            if r["outcome"] == "stopped":          # the machine ended it: that says nothing about the change
                return "stopped", [r]
            runs.append(r)
            if tree and (len(runs) > 1 or r["outcome"] != "passed"):
                self.tell("tried", tree=tree, check=name, outcome=r["outcome"], why=say(r["why"], 200), commit=commit,
                          text=say(f"{name} on {commit[:12]}: {r['outcome']} {r['why']}", 300))
        return runs[-1]["outcome"] if len(runs) == 1 and runs[0]["outcome"] == "passed" else \
            "flaky" if runs[-1]["outcome"] == "passed" else "failed", runs

    def unusable(self, c):
        """(what, why) when a candidate can't be landed whatever its checks say, or None."""
        if any(p == checks.FILE or checks.FILE.startswith(p + "/") for p, _ in self.m.changes(c["base"], c["commit"])):
            try:
                self.m.map(c["commit"])
            except checks.BadMap as e:     # landing it would leave nothing that can check the change after it
                return "list of checks", f"it makes the list of checks unusable: {e}"
        if path := self.m.filtered(c["commit"]):
            return "files as stored", f"{say(path, 80)} goes through a filter (such as Git LFS), so what is tested wouldn't be what lands"
        return None

    def examine(self, c, state, split=False, also=()):
        """Run everything the candidate needs, and `also`, now. {"outcome": passed, failed, flaky, stopped, budget or gone (failed a check
        that isn't in the list any more), "why", "check", ...}."""
        began, out = time.monotonic(), {"outcome": "passed", "why": "", "check": "", "tries": []}
        if bad := self.unusable(c):
            return {**out, "outcome": "failed", "check": bad[0], "why": bad[1]}
        # What failed on these files before isn't forgotten: whatever is selected now, whoever asks, and on whatever they stand.
        # Asked of the board now: the other half of a batch may have been the very same files.
        known = queue(self.ctx.state())["failed"].get(f"{self.m.key} {c['tree']}", {})
        if gone := next((n for n in known if n not in self.conf["checks"]), None):
            return {**out, "outcome": "gone", "check": gone, "why": known[gone][0][1]}
        for name, rows in known.items():
            steady = all(x[0] != "passed" for x in rows)
            if steady or self.conf["flaky"] == "hold":
                return {**out, "outcome": "failed" if steady else "flaky", "check": name, "why": rows[0][1]}
        if self.spent >= (self.asked_budget or self.conf["budget"]):
            return {**out, "outcome": "budget"}
        self.spent += 1
        copy = self.copy(c["commit"])
        try:
            sel = c["selection"] = self.selection(c, state, [*known, *also])
            c["green"] = sel["covers"]
            for name in sel["checks"]:
                said, runs = self.ask(name, copy, c["commit"], c["tree"])
                if said == "flaky" and self.conf["flaky"] == "allow":
                    self.notes.append(f"The check {name} failed, then passed on the same files. The project allows that.")
                elif said != "passed":
                    r = runs[0]
                    out.update(outcome=said, check=name, why=r["why"], code=r["code"], tries=[{"outcome": x["outcome"]} for x in runs],
                               output=tail(r["log"], (copy[0], self.dir)))
                    break
        finally:
            self.m.drop(copy[0])
        if out["outcome"] != "passed":      # kept for whoever looks into it
            with contextlib.suppress(GitError):
                self.m.git("update-ref", f"refs/failed/{self.run}-{self.n}", c["commit"])
        said = {"passed": "passed", "flaky": f"held, {out['check']} failed and then passed"}.get(
            out["outcome"], f"{out['check']} {out['outcome']}: {out['why']}")
        self.tell("result", tasks=c["order"], members=c["members"], commit=c["commit"], outcome=out["outcome"], check=out["check"],
                  why=say("" if out["outcome"] == "passed" else said, 300), tries=out["tries"], split=split, secs=round(time.monotonic() - began, 1),
                  text=say(f"{numbers(c['order'])}: {said}", 300))
        return out

    def to_blame(self, c, name):
        """Is it for the builder to look into? Not when the target moved meanwhile. When the target fails the check too, that only tells
        where to look: the failure stays with these files, and the queue stops here until the target is repaired."""
        r = self.once(name, c["base"]) if name in self.conf["checks"] else {"outcome": "passed"}
        if r["outcome"] == "failed":           # written down for these files, also when the target has just left it: it can come back
            self.tell("broken", tree=self.m.tree(c["base"]), commit=c["base"], check=name, why=say(r["why"]), text=f"{self.target} itself fails the check {name}")
        if not self.still(c["base"]):
            return False
        if r["outcome"] == "stopped":
            raise Stop(f"{numbers(c['order'])} stay in the queue: {name} fails, and on {self.target} itself {r['why']}")
        if r["outcome"] == "failed":
            raise Stop(self.repair(name, r["why"]))
        return True

    def once(self, name, commit):
        """One check on the target itself, after the project's first steps like everywhere else."""
        copy = self.copy(commit)
        try:
            for step in checks.in_order(self.conf, {*self.conf["first"], name}):
                r = self.one(step, copy, commit)
                if step == name:
                    return r
                if r["outcome"] != "passed":
                    return {**r, "why": f"its step {step} fails: {r['why']}"}
        finally:
            self.m.drop(copy[0])

    def repair(self, name, why):
        return (f"{self.target} itself fails the check {name} ({why}). Whoever looks after {self.target} has to repair that, by hand or with a "
                "change that passes this check: `box team merge land ID` lands just that one. Nothing else lands there until then, and "
                "nobody's change is returned for it")

    def ailing(self, base):
        """{check: why it still fails, or ""} of what a target was ever seen to fail with these very files."""
        tree = self.m.tree(base)
        known = queue(self.ctx.state())["broken"].get(f"{self.m.key} {tree}", {})
        rows = {name: x["why"] if x["now"] else "" for name, x in known.items() if name in self.conf["checks"]}
        for name in [n for n in rows if rows[n]]:
            if self.once(name, base)["outcome"] == "passed":
                self.tell("mended", tree=tree, commit=base, check=name, text=f"{self.target} passes the check {name} now")
                rows[name] = ""
        return rows

    def still(self, base):
        """Is the target where it was judged? What failed against an older one says nothing now, and everything starts over."""
        self.tip = self.m.fetch(self.target)
        if self.tip == base:
            return True
        self.moved(f"{self.target} moved during the checks")
        return False

    # -- results --

    def send_back(self, m, kind, why, **more):
        """Return exactly what was judged to whoever built it: on the queue, and as a `blocked` so their agent hears of it."""
        out = more.pop("out", "")
        try:
            self.tell("back", members=[m], kind=kind, why=say(why, 300), out=out, text=say(f"#{m[0]}: {why}", 300), **more)
        except ValueError as e:         # what is there now gets its own turn
            self.moved(str(e))
            return
        self.back.append({"task": m[0], "kind": kind, "why": why, **more, **({"output": out} if out else {})})
        self.settle()

    def moved(self, why):
        """Something changed under the run, which starts over then. Not for ever."""
        self.notes.append(say(why).capitalize() + ".")
        self.changes += 1
        if self.changes > 5:
            raise Stop(f"{self.target} or the queue keeps changing while the changes are checked. Ask again when it's quieter")

    def settle(self):
        """Finish what an interrupted run recorded and didn't get to say on the task itself."""
        state = self.ctx.state()
        for i, e in queue(state)["entries"].items():
            k = state["tasks"].get(i)
            if place(e["repo"], e["target"]) != self.where or not k or k["state"] == "done":
                continue
            if e["state"] == BACK and not e["told"]:
                if e.get("kind") == "outdated":
                    self.quietly({"type": "blocked", "task": i, "judged": member(e), "text": f"Merging into {e['target']}: {e['why']}. When its current version is "
                                  f"ready, `box team merge submit {i}` brings that in."})
                    continue
                self.attempt("fail", k, "build", e["commit"], child="failed", judged=member(e))
                a = sbteamattempt.current(self.ctx.state()["tasks"][i])
                text = f"Merging into {e['target']}: {e['why']}. Fix it"
                if isinstance(a, dict) and a.get("state") == "published" and a.get("commit") == e["commit"]:
                    text += f", end this attempt (`box team attempt fail {i} --gen {a.get('gen')} --commit {e['commit']}`)"
                text += f", publish a new commit, then `box team merge submit {i}`."
                self.quietly({"type": "blocked", "task": i, "judged": member(e), "text": text + ("\n" + "\n".join(e["out"].splitlines()[-10:]) if e["out"] else "")})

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
        """Pushes nobody heard the end of, and landings only the board tells of. The remote knows, and nothing else is needed for
        this: neither the project's list of checks nor a target branch that is still there."""
        for p in list(queue(self.ctx.state())["pushes"].values()):
            if place(p["repo"], p["target"]) != self.where or p["state"] == "landed":
                continue
            if tip and all(self.m.within(c, tip) for c in _pins(p["commit"], p["members"])):
                self.record(p["commit"], p["members"])
            elif p["state"] == "sent":
                self.tell("refused", commit=p["commit"], members=p["members"], why="an earlier push never arrived", text="an earlier push never arrived")
        self.settle()

    def record(self, commit, members):
        """Every revision was just seen on the remote: the tasks are done, all at once."""
        saw(self.m.key, self.target, commit, members)
        state = self.ctx.state()
        if queue(state)["pushes"][push_of({"repo": self.m.key, "target": self.target, "commit": commit, "members": members})]["state"] == "landed":     # another account wrote it down, and now this one has seen it too
            return
        for i, build, test, _ in members:
            for stage, sha in (("build", build), ("test", test)) if i in state["tasks"] else ():
                self.attempt("accept", state["tasks"][i], stage, sha)
        try:
            self.tell("landed", commit=commit, members=members, text=f"{numbers(m[0] for m in members)} landed on {self.target} as {commit[:12]}")
        except (Stop, ValueError) as e:
            raise Stop(f"{commit[:12]} is on {self.target}, but this run may not write that down ({e}). The next one will") from None
        entries = queue(self.ctx.state())["entries"]
        done = [m[0] for m in members if (e := entries.get(m[0])) and e["state"] == LANDED]
        self.landed.append({"commit": commit, "tasks": done})
        self.notes += [f"Task #{m[0]} isn't done: {entries[m[0]]['why']}." for m in members if m[0] in entries and m[0] not in done]

    def judged(self, c, state):
        return (self.m.new_commits(c["base"], c["commit"]), ground(state, c["members"]), f"{self.m.key} {c['tree']}",
                f"{self.m.key} {self.m.tree(c['base'])}", c["green"],
                self.conf["flaky"] == "hold")

    def as_judged(self, c, state):
        """Asked once more before saying that it passes: is all of it still so?"""
        if not self.still(c["base"]):
            return False
        c["judged"] = self.judged(c, state)
        if why := overtaken(self.ctx.state(), c["members"], self.where, c["judged"]):
            self.moved(why)
        return not why

    def push(self, c, state):
        """Land a candidate that has just passed. The board takes the push only if everything is as it was
        judged, and the remote only while the target is still at the commit it was tested on."""
        if not self.still(c["base"]):
            return
        JUDGED[c["commit"]] = self.judged(c, state)
        try:
            self.tell("push", commit=c["commit"], base=c["base"], members=c["members"],
                      text=f"pushing {numbers(c['order'])} to {self.target}")
        except ValueError as err:
            return self.moved(str(err))
        finally:
            JUDGED.pop(c["commit"], None)
        why = "the remote didn't take it"
        if c["commit"] != c["base"]:
            try:
                ref = f"refs/heads/{self.target}"
                self.m.git("push", "-q", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:{c['base']}", self.m.url,
                           f"{c['commit']}:{ref}", net=True)
            except GitError as err:
                why = str(err)
        try:                                 # whatever the push said, the remote has the last word
            tip = self.m.fetch(self.target)
        except GitError:
            raise Stop("the push was sent and the remote doesn't answer now, so nobody knows yet whether it arrived. Run the same command "
                       "again: it looks there first") from None
        if tip and all(self.m.within(x, tip) for x in _pins(c["commit"], c["members"])):
            return self.record(c["commit"], c["members"])
        self.tell("refused", commit=c["commit"], members=c["members"], why=say(f"the push was refused: {why}", 300), text=say(f"the push was refused: {why}", 300))
        if tip != c["base"]:
            return self.moved(f"{self.target} moved at the last moment")
        raise Stop(f"the remote refused the push: {why}. Nothing landed, and the changes stay in the queue")

    # -- the whole way --

    def read_map(self, publish=False):
        self.conf = opted_in(self.m, self.tip)
        if publish and (not self.conf["land"] or self.target not in self.conf["targets"]):
            raise Stop(f"this project doesn't let the queue land changes on {self.target}. `box team merge check` tests them without "
                       f"landing; a person of the project turns landing on in {checks.FILE}")

    def go(self, publish, only=()):
        """Land batch after batch, or check one. Every round starts from the remote and the board as they are now, and lands
        something, returns something or stops."""
        while True:
            self.tip = base = self.m.fetch(self.target)
            self.reconcile(base)
            if not base:
                raise Stop(f"the repository has no branch {self.target}")
            self.read_map(publish)
            state = self.ctx.state()
            self.plan = arrange(state, self.m, self.conf, self.where, base, only)
            order, split = self.plan["batch"], False
            if not order:
                return
            ailing = self.ailing(base)
            while True:
                c, clashes, _ = self.candidate(base, order, self.plan["needs"], state)
                if any(alone for *_, alone in clashes) and not self.still(base):
                    c = None
                    break
                for i, files, alone in clashes:
                    names = ", ".join(say(f, 80) for f in files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
                    if alone:
                        self.send_back(member(queue(state)["entries"][i]), "conflict", f"it conflicts with {self.target} in {names}",
                                       paths=[say(f) for f in files[:20]])
                    elif not split:
                        self.notes.append(f"Task #{i}: it conflicts with a change that goes first, in {names}. Its turn comes once that landed.")
                r = self.examine(c, state, split, ailing) if c else {"outcome": ""}
                if r["outcome"] == "failed" and ailing.get(r["check"]):       # only what passes it may land here, and nobody is returned
                    raise Stop(self.repair(r["check"], ailing[r["check"]]))
                if r["outcome"] != "failed" or len(c["order"]) == 1:
                    break
                order, split = c["order"][:len(c["order"]) // 2], True       # the first half by itself; the rest has its turn after it
            if not c:
                continue
            if r["outcome"] == "passed":
                if publish:
                    self.push(c, state)
                    continue
                if not self.as_judged(c, state):
                    continue
                self.passed.append({"commit": c["commit"], "base": base, "members": c["members"], "tasks": c["order"], "checks": c["selection"]["checks"],
                                    "widened": [say(w) for w in c["selection"]["wide"]]})
                self.sure[c["commit"]] = c["judged"]
                return
            stay, name = f"{numbers(c['order'])} stay in the queue: ", r["check"]
            if r["outcome"] == "budget":
                raise Stop(stay + "the limit of test runs is used up. `--budget` allows more")
            if r["outcome"] == "stopped":
                raise Stop(f"{stay}{r['why']}")
            if r["outcome"] == "gone":
                raise Stop(f"{stay}these files failed the check {name} ({r['why']}), which isn't in the project's list any more, so nothing can "
                           "show that they are right now. Put the check back, or publish the change with other files. `box team merge land ID` "
                           "lands others meanwhile")
            if r["outcome"] == "flaky":
                raise Stop(f"{stay}the check {name} failed ({r['why']}), then passed on these exact files. Correct the check or the change, or "
                           "let the project allow such checks")
            if not self.to_blame(c, name):
                continue
            beside = sorted(i for x in self.landed for i in x["tasks"])
            self.send_back(c["members"][0], "failed", f"the check {name} fails ({r['why']})"
                           + (f", tested together with {numbers(beside)}" if beside else ""),
                           check=name, code=r.get("code"), out=r.get("output", ""), command=command(self.conf, name))

    def report(self, stopped="", asked=()):
        tip = ""
        if asked or self.passed:       # what is said to pass, or to have landed, is so on the remote as it is now
            with contextlib.suppress(GitError):
                tip = self.m.fetch(self.target)
        state = self.ctx.state()
        q, plan = queue(state), self.plan or {}
        old = [r for r in self.passed if r["base"] != tip or overtaken(state, r["members"], self.where, self.sure[r["commit"]])]
        self.passed = [r for r in self.passed if r not in old]
        self.notes += [f"{numbers(r['tasks'])} passed, but {self.target} or the queue changed since. Ask again." for r in old]
        gone = {t for r in self.landed for t in r["tasks"]} | {t for r in self.passed for t in r["tasks"]} | {b["task"] for b in self.back}
        left = [i for i, e in q["entries"].items() if place(e["repo"], e["target"]) == self.where and e["state"] == WAITING and i not in gone]
        why = {w["task"]: w["why"] for w in plan.get("waiting", [])}
        fine = {t for r in self.passed for t in r["tasks"]}
        for i in dict.fromkeys(asked):
            if (e := q["entries"].get(i)) and e["state"] == LANDED:
                if tip and on_target(self.m, e, tip):
                    fine.add(i)
                else:
                    self.notes.append(f"Task #{i} landed once, and {self.target} " + ("doesn't have it now." if tip else "can't be asked now."))
        missing = [i for i in dict.fromkeys(asked) if i not in fine]
        return {"ok": not stopped and not self.back and not missing and not old, "missing": missing, "repo": self.m.key, "target": self.target, "base": self.tip, "landed": self.landed,
                "passed": self.passed, "back": self.back, "stopped": stopped, "notes": self.notes, "runs": self.spent,
                "waiting": [{"task": i, "why": why.get(i) or q["entries"][i]["why"] or "its turn comes later"} for i in left],
                "logs": self.dir}


def on_target(m, e, tip):
    """Is all of a landed submission there?"""
    return all(m.within(c, tip) for c in (e["landed"], e["commit"], e["test"]) if c)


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
    if path := m.filtered(tip):
        raise Stop(f"{say(path, 80)} goes through a filter (such as Git LFS). The queue tests files exactly as they are stored, so it can't work "
                   "for this project")
    if conf is None:
        raise Stop(f"this project hasn't turned the merge queue on. It does so with a file {checks.FILE} on the target branch")
    return conf


# ---------- commands ----------

def ready():
    """The queue is built but not released (docs/team-merge.md). Its tests, and whoever works on it, turn it on for themselves."""
    return os.environ.get("TREEHOUSE_MERGE_QUEUE") == "try"


NOT_READY = ("The merge queue isn't ready for use yet. Merge reviewed work the way the project does it now, then close its task: "
             "box team attempt finish ID (or box team done ID for a task without attempts).")


def arguments(sub, commands):
    """Add this part's commands to argparse's subparsers, and its options to the ones in `commands` (task, claim)."""
    x = sub.add_parser("merge", **({"help": "put reviewed changes together, check them once and land them"} if ready() else {}),
                       description="Put the published changes of tasks together, check them once and land them. Only for projects that "
                                   f"have a file {checks.FILE} on the target branch. preview changes nothing; check tests and pushes "
                                   "nothing; land pushes, where the project allows it.")
    x.add_argument("op", choices=["submit", "withdraw", "preview", "check", "land", "status"])
    x.add_argument("ids", nargs="*", type=int, metavar="ID", help="tasks (preview, check and land: only these and what they need)")
    x.add_argument("--repo", help="a repository's address, or a folder of yours whose origin it is (default: the team's repository)")
    x.add_argument("--target", help="the branch changes go to (default: the repository's main one)")
    x.add_argument("--budget", type=int, help="how many batches this may test at most, the parts of a failed one included")
    x.add_argument("--focused", action="store_true", help="check: only what the changed files need, for a worker's own check")
    x.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON output")


def fields(a, ctx):
    """What this part's options add to the event of an ordinary command."""
    return {}


def run(a, ctx):
    """Do the command if it is this part's: its exit code. None: not mine."""
    if a.cmd != "merge":
        return None
    if not ready():
        ctx.out({"ok": False, "error": NOT_READY}, NOT_READY)
        return 1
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
    tip = m.tip(target)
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
        try:
            ctx.append(ev)
            rows.append({"task": i, "ok": True, "commit": build, "note": f"#{i} is in the queue for {target}"})
        except ValueError as err:
            e2, text = queue(ctx.state())["entries"].get(i), str(err)      # asked again after a lost answer: that's fine, and nothing changed
            same = bool(e2 and (e2["commit"], e2["test"]) == (build, test) and (e2["repo"], e2["target"]) == (m.key, target)
                        and e2["state"] in (WAITING, PUSHING, LANDED))
            if same and e2["state"] == LANDED and not on_target(m, e2, tip):
                same, text = False, f"task #{i} landed once, and {target} doesn't have it now. Its work needs a new task"
            rows.append({"task": i, "ok": same, "commit": build, "note" if same else "error": text})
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
    w.tip = m.tip(target)
    w.conf = opted_in(m, w.tip)
    state = ctx.state()
    p = arrange(state, m, w.conf, w.where, w.tip, a.ids)
    c, clashes, dropped = w.candidate(w.tip, p["batch"], p["needs"], state)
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
    if not any(p["state"] != "landed" and place(p["repo"], p["target"]) == w.where for p in queue(ctx.state())["pushes"].values()):
        w.tip = m.tip(target)
        w.read_map(publish)          # a project that didn't opt in never sees a claim
    with w.claimed():
        try:
            w.go(publish, a.ids)
        except (Stop, GitError) as e:
            stopped = str(e)
    res = w.report(stopped, a.ids)
    lines = [f"Landed on {target}: {numbers(r['tasks'])} as {r['commit'][:12]}" for r in res["landed"]]
    lines += [f"Passed together: {numbers(r['tasks'])} ({', '.join(r['checks'])}). Nothing was pushed." for r in res["passed"]]
    for b in res["back"]:
        lines.append(f"Back to its builder: #{b['task']}, {b['why']}")
        lines += [f"  Command: {b.get('command')}"] * bool(b.get("command")) + ["  " + ln for ln in b.get("output", "").splitlines()[-8:]]
    lines += res["notes"] + [f"Stopped: {stopped}."] * bool(stopped)
    lines += [f"Waiting: #{x['task']}, {x['why']}" for x in res["waiting"]]
    lines += [f"Not among those that {'landed' if publish else 'passed'}, though asked for: {numbers(res['missing'])}"] * bool(res["missing"])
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
    w = Work(ctx, m, target)
    known(a, ctx, w.where)
    m.sweep()
    w.tip = m.tip(target)
    w.conf, state = opted_in(m, w.tip), ctx.state()
    p = arrange(state, m, w.conf, w.where, w.tip, a.ids)
    # All that was asked for at once, whatever the size of a batch.
    c, clashes, _ = w.candidate(w.tip, p["batch"] + p["later"], p["needs"], state)
    if not c:
        raise Stop(f"none of {numbers(a.ids)} can be checked: " + "; ".join([*(f"#{x['task']} {x['why']}" for x in p["waiting"]),
                                                                          *(f"#{i} conflicts" for i, *_ in clashes)] or ["they landed already"]))
    why = {x["task"]: x["why"] for x in p["waiting"]} | {i: f"it conflicts in {', '.join(say(f, 80) for f in files[:5])}" for i, files, _ in clashes}
    missing = [{"task": i, "why": why.get(i, "it landed already, or needs a change that conflicts")} for i in dict.fromkeys(a.ids) if i not in c["order"]]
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
    c["green"] = None         # what landing needs besides, such as a check that failed here before, isn't its business
    ok = all(r["outcome"] == "passed" for r in rows) and not missing
    if ok and not w.as_judged(c, state):
        raise Stop(f"{w.notes[-1].rstrip('.')}. Ask again")
    ctx.out({"ok": ok, "target": target, "commit": c["commit"], "tasks": c["order"], "missing": missing, "checks": rows, "widened": [say(x) for x in sel["wide"]], "logs": w.dir},
            "\n".join([*(f"{r['check']}: {r['outcome']}" + (f", {r['why']}" if r["why"] else "") for r in rows),
                       "" if rows else "No path of this change has a check of its own.",
                       *(f"Not checked: #{x['task']}, {x['why']}" for x in missing),
                       "Before landing, everything required still runs on the changes together."]).strip())
    return 0 if ok else 1


def look_up(a, ctx):
    """See for ourselves what the board says landed: in the repository asked about, and those this account worked with before."""
    open_ = {}
    for ev in ctx.events():
        if landed(ev) and not confirmed(ev):
            open_.setdefault((ev["repo"], ev["target"]), []).append(ev)
    asked = where_is(a.repo, ctx) if a.repo else None
    for (key, target), rows in list(open_.items())[:5]:
        with contextlib.suppress(OSError, Stop, GitError):
            url = asked[0] if asked and asked[1] == key else ""
            if not url:
                with open(os.path.join(Mirror.place(ctx, key), "address")) as f:
                    url = f.read()
                if where_is(url, ctx)[1] != key:
                    continue
            m = Mirror(ctx, url, key)
            tip = m.fetch(target)
            for ev in rows if tip else ():
                if all(m.within(c, tip) for c in _pins(ev["commit"], ev["members"])):
                    saw(key, target, ev["commit"], ev["members"])


def cmd_status(a, ctx):
    """The queue as the board has it. Asks a remote only about landings this account hasn't seen itself."""
    look_up(a, ctx)
    state = ctx.state()
    q, now = queue(state), time.time()
    rows = [{**{n: e[n] for n in ("task", "repo", "target", "commit", "state", "why", "ts")}, "title": say((state["tasks"].get(i) or {}).get("title"), 100),
             "landed": e.get("landed", ""), "unconfirmed": e["said"],
             "why": f"somebody wrote that it landed as {e['said'][:12]}, and the remote doesn't confirm it" if e["said"] else e["why"] or (not_ready(state, e) if e["state"] == WAITING else "")}
            for i, e in sorted(q["entries"].items()) if not a.ids or i in a.ids]
    c = q["counts"]
    counts = {"runs": c["runs"], "landed": c["landed"], "batches": c["batches"], "runs_avoided": max(0, c["landed"] - c["runs"]),
              "recovery_runs": c["split_runs"], "recovery_secs": round(c["split_secs"]),
              "wait_average_secs": round(c["waited"] / c["landed"]) if c["landed"] else 0, "wait_longest_secs": round(c["waited_most"])}
    claims = [{"where": w, "by": x["by"], "since": x["since"]} for w, x in q["claims"].items() if _live(x, now)]
    words = {WAITING: "waiting", PUSHING: "being pushed", LANDED: "landed", BACK: "back to its builder"}
    lines = [f"{say(x['by'])} is merging into {x['where'].split(' ')[-1]}, for {int(now - x['since']) // 60} min" for x in claims]
    broken = {(files.split(" ")[0], x["target"], n): x for files, b in q["broken"].items() for n, x in b.items() if x["now"]}
    lines += [f"{t} itself failed the check {n} at {x['at'][:12]} ({say(x['why'])}). Unless it moved, that has to be repaired first"
              for (_, t, n), x in broken.items()]
    lines += [f"#{r['task']} {r['title']}: {words[r['state']]}" + (f", {say(r['why'])}" if r["why"] else "") for r in rows
              if r["state"] != LANDED or a.ids]
    lines = lines or ["Nothing is in the merge queue."]
    if c["runs"]:
        lines.append(f"This team so far: {c['landed']} landed, with {c['runs']} test runs ({counts['runs_avoided']} fewer than one each), "
                     f"{c['split_runs']} of them to find out what failed. A change waited {counts['wait_average_secs'] // 60} min on average.")
    ctx.out({"ok": True, "entries": rows, "claims": claims, "broken": [{"repo": r, "target": t, "check": n, "commit": x["at"], "why": x["why"]} for (r, t, n), x in broken.items()], "runs": q["runs"][-20:], "counts": counts}, "\n".join(lines))
    return 0


OPS = {"submit": cmd_submit, "withdraw": cmd_withdraw, "preview": cmd_preview, "check": cmd_check, "land": cmd_land, "status": cmd_status}
