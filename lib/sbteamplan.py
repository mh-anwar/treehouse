"""What is ready, what is blocked and why (#316): `box team plan`, `update`, `freeze`, `unfreeze`.

A part of `box team` (lib/sbteam.py lists them); the contract between the parts is docs/team-work.md, how this one decides
is docs/team-plan.md. What it adds to the folded board: k["plan"] (parent, needs, paths, provides, requires, kind, priority,
accept, draft), state["freeze"], state["version"], state["starts"] and state["planner"]. The planner is a pure function of
the folded board and a time: it starts nothing, runs nothing and writes nothing. Stdlib only, runs as the calling user, and
never imports sbteam: run() gets a Context."""

import argparse
import functools
import math
import re
import subprocess
import sys
import time

TYPES = ("update", "freeze", "unfreeze")
FIELDS = ("parent", "needs", "paths", "provides", "requires", "kind", "priority", "accept")
KINDS = ("code", "test", "review", "docs", "research")
PRIORITIES = ("low", "normal", "high", "urgent")
NORMAL = PRIORITIES.index("normal")
READS_ONLY = ("review", "research")   # these change no files, so nobody's edits are in their way
STATES = ("ready", "clarify", "draft", "blocked", "active", "done")

MAX_NEEDS, MAX_PATHS, MAX_NAMES, MAX_ACCEPT = 50, 40, 20, 20
MAX_PATH, MAX_SENTENCE = 200, 300
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._/:-]{0,59}")
COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")
REV_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}")

QUIET_S = 20 * 60        # work without a word for this long is called quiet
OLD_S = 3600             # ready for this long: may get one of the turns below
OLD_TURN = 4             # every fourth start goes to the task that has been ready longest
BOOSTED = 3              # how many tasks of one account may go first for their priority
WIDE_PATTERNS = 8        # more expected paths than this is broad work
SHORT_REVIEW_FILES = 10
SHOWN = 5                # names listed before "and N more"
MAX_OVERLAPS = 50


# ---------- reading values that anybody may have written ----------

def _text(v, n=MAX_SENTENCE):
    """One line without control characters: a title must not be able to move somebody's cursor."""
    if not isinstance(v, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in v).split())[:n]


def _id(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _time(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0


def _path(v):
    """A path or pattern relative to the repository, in one spelling; None when it isn't one."""
    if not isinstance(v, str) or not v.isprintable() or len(v) > MAX_PATH:
        return None
    v = v.strip()
    if not v or v[0] in "/~" or "\\" in v:
        return None
    parts = [p for p in v.split("/") if p not in ("", ".")]
    if ".." in parts:
        return None
    if not parts:
        return "**"
    return "/".join(parts) + ("/**" if v.endswith("/") and parts[-1] != "**" else "")


def _name(v):
    v = v.strip().lower() if isinstance(v, str) else ""
    return v if NAME_RE.fullmatch(v) else None


LISTS = {"needs": (_id, MAX_NEEDS, "task numbers like 3"),
         "paths": (_path, MAX_PATHS, "paths inside the repository, like lib/api.py or web/**"),
         "provides": (_name, MAX_NAMES, "names like api-schema"), "requires": (_name, MAX_NAMES, "names like api-schema"),
         "accept": (lambda v: _text(v) or None, MAX_ACCEPT, "sentences")}


def _field(name, value):
    """(clean value or None for empty, what is wrong or ""). What is good of a list with bad entries is kept."""
    if value is None or value == "" or value == []:
        return None, ""
    if name == "parent":
        return _id(value), "" if _id(value) else "the parent is a task number"
    if name in ("kind", "priority"):
        known = KINDS if name == "kind" else PRIORITIES
        good = value if isinstance(value, str) and value in known else None
        return good, "" if good else f"{name} is one of {', '.join(known)}"
    one, most, what = LISTS[name]
    if not isinstance(value, list):
        return None, f"{name} is a list of {what}"
    good = [one(v) for v in value]
    bad = next((v for v, g in zip(value, good) if g is None), None)
    good = list(dict.fromkeys(g for g in good if g is not None))
    err = f"{name} takes {what}, not {_text(str(bad), 60)!r}" if bad is not None else \
        f"{name}: {most} at most" if len(good) > most else ""
    if name != "accept":
        good.sort()
    return good[:most] or None, err


def _draft(value):
    """A clean draft ({"spec", "on"}) or None."""
    if not isinstance(value, dict) or not isinstance(value.get("on"), dict):
        return None
    spec, on = _path(value.get("spec")), {}
    for i, rev in list(value["on"].items())[:MAX_NEEDS * 2]:
        if not (isinstance(i, str) and i.isascii() and i.isdigit() and len(i) < 16):
            return None
        if not isinstance(rev, str) or (rev and not COMMIT_RE.fullmatch(rev)):
            return None
        on[str(int(i))] = rev
    return {"spec": spec, "on": on} if spec and "*" not in spec and on else None


# ---------- the board ----------

def _who(ev):
    by, label = _text(ev.get("by"), 40) or "?", _text(ev.get("as"), 40)
    return f"{by}/{label}" if label else by


def fold(state, ev):
    """Apply one event to the board's state."""
    t = ev.get("type")
    state["version"] = ev.get("id")
    state.setdefault("freeze", None)
    state.setdefault("planner", "on")
    state.setdefault("starts", 0)
    if t == "task":
        k = state["tasks"].get(ev.get("id"))
        if k is not None:
            k["plan"] = {f: v for f in FIELDS if (v := _field(f, ev.get(f))[0]) is not None}
    elif t == "claim" or (t == "attempt" and ev.get("op") == "start"):
        state["starts"] += 1
    elif t == "freeze":
        mode = "deadline" if ev.get("mode") == "deadline" else "freeze"
        state["freeze"] = {"mode": mode, "why": _text(ev.get("text")), "by": _who(ev), "ts": _time(ev.get("ts"))}
    elif t == "unfreeze":
        state["freeze"] = None
    elif t == "update" and isinstance(ev.get("set"), dict):
        new = ev["set"]
        if ev.get("task") is None:
            if new.get("planner") in ("on", "off"):
                state["planner"] = new["planner"]
            return
        k = state["tasks"].get(_id(ev["task"]))
        if k is None:
            return
        plan = k.setdefault("plan", {})
        for f in FIELDS:
            if f not in new:
                continue
            v, err = _field(f, new[f])
            if v is not None:
                plan[f] = v
            elif not err:
                plan.pop(f, None)
            else:
                continue
            plan["changed"] = ev.get("id")
        if "draft" in new:
            d = _draft(new["draft"])
            if d:
                plan["draft"] = {**d, "by": _who(ev), "ts": _time(ev.get("ts"))}
            elif not new["draft"]:
                plan.pop("draft", None)


def _plan(k):
    p = k.get("plan")
    return p if isinstance(p, dict) else {}


def _name_of(k):
    return f'#{k["id"]} "{_text(k.get("title"), 60)}"'


def _attempt(k, stage="build"):
    """The newest attempt of a stage (the field is described in docs/team-work.md), or {}."""
    tries = k.get("attempts")
    return next((a for a in reversed(tries if isinstance(tries, list) else [])
                 if isinstance(a, dict) and a.get("stage") == stage), {})


def _published(k):
    a = _attempt(k)
    c = a.get("commit")
    return c if a.get("state") in ("published", "accepted") and isinstance(c, str) and COMMIT_RE.fullmatch(c) else ""


def _busy(k):
    """Somebody has this task: it is not new work any more."""
    return k["state"] != "done" and bool(
        k.get("owner") or _attempt(k).get("state") in ("running", "uncertain", "published"))


def _providers(state):
    out = {}
    for i in sorted(state["tasks"]):
        for name in _plan(state["tasks"][i]).get("provides", ()):
            out.setdefault(name, []).append(i)
    return out


def _deps(state, k, providers):
    """Every task this one waits for or has waited for: named itself, or as the provider of an interface."""
    p, found = _plan(k), set()
    found.update(i for i in p.get("needs", ()) if i in state["tasks"])
    for name in p.get("requires", ()):
        found.update(providers.get(name, ()))
    return found - {k["id"]}


def _circles(edges):
    """{task: every task of its circle}, for tasks that wait for each other (Tarjan, without recursion: a hand-made board
    can hold a chain of any length)."""
    index, low, stack, on, out = {}, {}, [], set(), {}
    for root in sorted(edges):
        if root in index:
            continue
        work = [(root, iter(sorted(edges[root])))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on.add(root)
        while work:
            node, rest = work[-1]
            nxt = next(rest, None)
            if nxt is None:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == index[node]:
                    group = []
                    while not group or group[-1] != node:
                        group.append(stack.pop())
                        on.discard(group[-1])
                    if len(group) > 1:
                        out.update(dict.fromkeys(group, sorted(group)))
            elif nxt not in edges:
                continue
            elif nxt not in index:
                index[nxt] = low[nxt] = len(index)
                stack.append(nxt)
                on.add(nxt)
                work.append((nxt, iter(sorted(edges[nxt]))))
            elif nxt in on:
                low[node] = min(low[node], index[nxt])
    return out


def _edges(state, providers, started=True):
    return {i: _deps(state, k, providers) for i, k in state["tasks"].items()
            if k["state"] != "done" and (started or not _busy(k))}


def _list(ids):
    ids = [f"#{i}" for i in ids]
    if len(ids) > SHOWN:
        ids = ids[:SHOWN] + [f"{len(ids) - SHOWN} more"]
    return ids[0] if len(ids) == 1 else ", ".join(ids[:-1]) + " and " + ids[-1]


# ---------- paths ----------

def _segments_meet(a, b):
    """Is there a name both patterns (`*` any run, `?` one character) match?"""
    if not any(c in "*?" for c in a + b):
        return a == b
    row = [True] + [False] * len(b)
    for j, d in enumerate(b, 1):
        row[j] = d == "*" and row[j - 1]
    for c in a:
        new = [c == "*" and row[0]]
        for j, d in enumerate(b, 1):
            if c == "*" or d == "*":
                new.append(row[j] or new[j - 1])
            else:
                new.append(row[j - 1] and (c == d or "?" in (c, d)))
        row = new
    return row[-1]


@functools.lru_cache(maxsize=65536)
def overlap(a, b):
    """Could one file match both? `*` stays within a folder, `**` doesn't, and a plain path also stands for what is in it.
    `[` and `{` are ordinary characters: web frameworks use them in file names."""
    a, b, fa, fb = a.split("/"), b.split("/"), _fixed(a), _fixed(b)
    if (len(fa) == len(a) and fb[:len(a)] == fa) or (len(fb) == len(b) and fa[:len(b)] == fb):
        return True
    # A last name with an extension is a file: `**/a.py` has no business inside `lib/b.py`.
    a, b = (p if any(c in p[-1] for c in "*?") or "." in p[-1][1:] else [*p, "**"] for p in (a, b))
    row = [True]
    for d in b:
        row.append(d == "**" and row[-1])
    for c in a:
        new = [c == "**" and row[0]]
        for j, d in enumerate(b, 1):
            if c == "**" or d == "**":
                new.append(row[j] or new[j - 1])
            else:
                new.append(row[j - 1] and _segments_meet(c, d))
        row = new
    return row[-1]


def _fixed(path):
    """The folders before a pattern's first wildcard."""
    out = []
    for seg in path.split("/"):
        if "*" in seg or "?" in seg:
            break
        out.append(seg)
    return tuple(out)


class _Paths:
    """Which tasks may touch the same files, without comparing every pair: two patterns can only meet when the fixed start
    of one is the start of the other's."""

    def __init__(self, tasks):
        self.at, self.under = {}, {}
        for k in tasks:
            if _plan(k).get("kind") in READS_ONLY:
                continue
            for p in _plan(k).get("paths", ()):
                start = _fixed(p)
                self.at.setdefault(start, {}).setdefault(p, []).append(k["id"])
                for n in range(len(start)):
                    self.under.setdefault(start[:n], {}).setdefault(p, []).append(k["id"])

    def meet(self, k):
        """[{"task", "paths"}] of the others that may touch what this one does."""
        if _plan(k).get("kind") in READS_ONLY:
            return []
        found = {}
        for mine in _plan(k).get("paths", ()):
            start = _fixed(mine)
            near = [self.at.get(start[:n], {}) for n in range(len(start) + 1)] + [self.under.get(start, {})]
            for other, ids in ((p, ids) for group in near for p, ids in group.items()):
                if any(i != k["id"] for i in ids) and overlap(mine, other):
                    for i in ids:
                        if i != k["id"]:
                            found.setdefault(i, set()).add(other)
        return [{"task": i, "paths": sorted(found[i])[:SHOWN]} for i in sorted(found)]


def broad(k):
    """Why this task counts as broad work, or "". Unknown paths aren't: nobody could say so for sure."""
    p = _plan(k)
    if p.get("kind") in ("test", *READS_ONLY):
        return ""
    paths = p.get("paths", ())
    if len(paths) > WIDE_PATTERNS:
        return f"it expects to touch {len(paths)} different paths"
    for path in paths:
        segs = path.split("/")
        wild = next((n for n, s in enumerate(segs) if s == "**" or (n < len(segs) - 1 and ("*" in s or "?" in s))), None)
        if wild is not None and wild <= 1:
            return f"{path} covers a large part of the project"
    return ""


# ---------- what a task waits for ----------

def _waits(state, k, providers, who=None):
    """[{"task", "why", "unclear"}]: everything an open task waits for. Locks of `who` itself don't count."""
    out, p, tasks = [], _plan(k), state["tasks"]

    def wait(task, start):
        other = tasks[task]
        doing = "nobody has started it" if not _busy(other) else \
            f"{_text(other.get('owner'), 80) or 'somebody'} is on it"
        out.append({"task": task, "why": f"{start} {_name_of(other)} ({doing})", "unclear": False})

    named = p.get("needs", ())
    for i in named:
        if i not in tasks:
            out.append({"task": None, "why": f"It needs #{i}, which is not a task on this board", "unclear": True})
        elif i != k["id"] and tasks[i]["state"] != "done":
            wait(i, "Waits for")
    for name in p.get("requires", ()):
        by = providers.get(name, ())
        if not by:
            out.append({"task": None, "why": f"No task provides {name} yet", "unclear": True})
        for i in by:
            if i != k["id"] and i not in named and tasks[i]["state"] != "done":
                wait(i, f"Needs {name} from")
    if p.get("kind") not in READS_ONLY and p.get("paths"):
        for path in sorted(x for x in state["locks"] if isinstance(x, str)):
            lock, clean = state["locks"][path], _path(path)
            if clean and lock.get("by") != who and any(overlap(clean, mine) for mine in p["paths"]):
                out.append({"task": None, "why": f"{clean} is being edited by {_text(lock.get('by'), 80)}", "unclear": False})
    return out


def blockers(state, k):
    """What an open task still waits for: [{"task": id or None, "why": text}], [] when nothing does."""
    if k["state"] == "done":
        return []
    return [{"task": w["task"], "why": w["why"]} for w in _waits(state, k, _providers(state))]


def _paused(state, k):
    """Why new work on this task waits for the whole team, or ""."""
    fr = state.get("freeze")
    if not fr:
        return ""
    why = f" ({fr['why']})" if fr["why"] else ""
    if fr["mode"] == "freeze":
        return f"New work is paused by {fr['by']}{why}"
    wide = "" if PRIORITIES.index(_plan(k).get("priority", "normal")) > NORMAL else broad(k)
    return f"Broad new work waits, {fr['by']} has set a deadline{why}: {wide}" if wide else ""


def refusal(state, k, who):
    """Why `who` may not start this task now, or None. Asked under the board's lock; work somebody already has goes on."""
    if k["state"] == "done" or _busy(k):
        return None
    paused = _paused(state, k)
    if paused:
        more = "box team unfreeze ends it" + ("; a task that can't wait needs a high priority"
                                              if state["freeze"]["mode"] == "deadline" else "")
        return f"task #{k['id']} can't start now. {paused}. ({more})"
    if state.get("planner") == "off" or not _plan(k):
        return None
    waits = _waits(state, k, _providers(state), who)
    if not waits:
        return None
    first = next((w["task"] for w in waits if w["task"]), None)
    text = "; ".join(w["why"] for w in waits[:3]) + (f"; and {len(waits) - 3} more" if len(waits) > 3 else "")
    return (f"task #{k['id']} can't start yet. {text}. (box team plan shows what is ready"
            + (f"; box team wait --task {first} returns when that one is finished)" if first else ")"))


def _revisions(state, k, providers=None):
    """{task id as text: the revision it published, or ""} of everything this one builds on."""
    return {str(i): _published(state["tasks"][i])
            for i in sorted(_deps(state, k, _providers(state) if providers is None else providers))}


def _draft_refusal(state, k, draft):
    if k["state"] == "done" or _busy(k):
        return f"task #{k['id']} has been started, so it needs no draft"
    waits = _waits(state, k, _providers(state))
    if not any(w["task"] for w in waits):
        return f"task #{k['id']} doesn't wait for another task: " + (waits[0]["why"] if waits else "claim it instead of drafting it")
    other = next((w["why"] for w in waits if not w["task"]), None)
    if other:
        return f"a draft would be a guess: {other}"
    late = [w["task"] for w in waits if not _published(state["tasks"][w["task"]])]
    if late:
        return f"a draft would be a guess: {_list(late)} published nothing yet"
    if _paused(state, k):
        return _paused(state, k)
    if draft["on"] != _revisions(state, k):
        return "what it builds on has changed meanwhile: look at the new revisions and record the draft again"
    return None


def check(state, ev):
    """Why this event may not be added now (asked under the board's lock), or None."""
    t = ev.get("type")
    if t == "claim" or (t == "attempt" and ev.get("op") == "start" and ev.get("stage", "build") == "build"):
        k = state["tasks"].get(_id(ev.get("task")))
        if k is None:
            return None
        seen = ev.get("seen")
        if t == "claim" and seen is not None and _plan(k).get("changed", 0) > (_id(seen) or 0):
            return f"the plan of #{k['id']} changed after the version you looked at: read it again (box team plan)"
        by, label = ev.get("by"), ev.get("as")
        return refusal(state, k, f"{by}/{label}" if label else by)
    if t == "freeze":
        if ev.get("mode") not in ("freeze", "deadline"):
            return "the mode is freeze or deadline"
        return None if _text(ev.get("text")) else "say why, so the others know when it ends"
    if t == "task":
        new = {f: ev[f] for f in FIELDS if f in ev}
        if not new:
            return None
        tid = (_id(state.get("version")) or 0) + 1   # the number it is about to get
        old = {"id": tid, "title": ev.get("text"), "state": "open", "owner": None, "plan": {}}
    elif t == "update":
        new = ev.get("set")
        if not isinstance(new, dict) or not new:
            return "nothing to change"
        if ev.get("task") is None:
            return None if set(new) == {"planner"} and new["planner"] in ("on", "off") else "which task?"
        tid = _id(ev["task"])
        old = state["tasks"].get(tid)
        if old is None:
            return f"no task #{_text(str(ev['task']), 20)}"
        unknown = sorted(str(f) for f in new if f not in (*FIELDS, "draft"))
        if unknown:
            return f"a plan has no {_text(unknown[0], 40)!r}"
    else:
        return None
    return _change_refusal(state, old, new)


def _change_refusal(state, old, new):
    tid, plan = old["id"], dict(_plan(old))
    for f in FIELDS:
        if f in new:
            v, err = _field(f, new[f])
            if err:
                return err
            plan.pop(f, None)
            if v is not None:
                plan[f] = v
    for i in plan.get("needs", ()) if "needs" in new else ():
        if i == tid:
            return f"#{tid} can't wait for itself"
        if i not in state["tasks"]:
            return f"it can't wait for #{i}: there is no such task"
    k = {**old, "plan": plan}
    after = {**state, "tasks": {**state["tasks"], tid: k}}
    if "parent" in new and plan.get("parent"):
        up, seen = plan["parent"], set()
        if up not in state["tasks"]:
            return f"there is no task #{up} it could be a part of"
        while up in after["tasks"] and up not in seen:
            if up == tid:
                return f"#{tid} can't be a part of itself (#{plan['parent']} already is a part of it)"
            seen.add(up)
            up = _plan(after["tasks"][up]).get("parent")
    # A circle that was there before doesn't stop a change: the change may be a step towards undoing it.
    if any(f in new for f in ("needs", "requires", "provides")):
        circle = _circles(_edges(after, _providers(after))).get(tid)
        if circle and tid not in _circles(_edges(state, _providers(state))):
            return f"{_list(circle)} would wait for each other, so none could ever start"
    if new.get("draft"):
        draft = _draft(new["draft"])
        if not draft:
            return "a draft is a file inside the repository, with the revisions it was written for"
        return _draft_refusal(after, k, draft)
    return None


# ---------- the preview ----------

def _ago(s):
    s = max(0, int(s))
    return "less than a minute" if s < 60 else f"{s // 60} min" if s < 5400 else \
        f"{s // 3600} hours" if s < 172800 else f"{s // 86400} days"


def _rank(ready, active, starts, now):
    """Give each ready row its place and the reason for it. In this order: urgency, whose turn it is among the accounts that
    asked for the work, how many others it frees, how long it has been ready. One start in OLD_TURN goes to the task that has
    been ready longest, so nothing waits behind a stream of newer work for ever."""
    def account(k):
        return _text(k.get("by"), 80).split("/")[0]

    running, mine = {}, {}
    for k in active:
        running[account(k)] = running.get(account(k), 0) + 1
    for r in ready:
        mine.setdefault(account(r["k"]), []).append(r)
    for who, rows in mine.items():
        rows.sort(key=lambda r: (-r["urgency"], -r["only"], -len(r["row"]["frees"]), r["since"], r["row"]["id"]))
        for n, r in enumerate(rows):
            r["turn"] = running.get(who, 0) + n
            if n >= BOOSTED:
                r["urgency"] = min(r["urgency"], NORMAL)
    best = sorted(ready, key=lambda r: (-r["urgency"], r["turn"], -r["only"], -len(r["row"]["frees"]), r["since"], r["row"]["id"]))
    old = sorted((r for r in ready if now - r["since"] >= OLD_S), key=lambda r: (r["since"], r["row"]["id"]))
    placed, best, old = set(), iter(best), iter(old)
    for n in range(len(ready)):
        pick = None
        if (starts + n) % OLD_TURN == OLD_TURN - 1:
            pick = next((r for r in old if r["row"]["id"] not in placed), None)
        turn = pick is not None
        pick = pick or next(r for r in best if r["row"]["id"] not in placed)
        row = pick["row"]
        placed.add(row["id"])
        row["rank"] = n + 1
        why = [f"Ready for {_ago(now - pick['since'])}"]
        if turn:
            why.append(f"one start in {OLD_TURN} goes to the task that has been ready longest")
        if row["priority"] != "normal":
            why.append(f"{row['priority']} priority")
        if row["frees"]:
            n_all, n_only = len(row["frees"]), pick["only"]
            why.append((f"{n_all} other task{'s wait' if n_all > 1 else ' waits'} for it")
                       + ("" if n_only == n_all else f", {n_only or 'none'} of them only for it"))
        if len(mine) > 1 and pick["turn"] and not turn:
            why.append(f"{account(pick['k'])} already has {pick['turn']} started or ahead of it")
        row["why"] = "; ".join(why)


def plan(state, now):
    """The whole preview, pure: the same board and time always give the same answer. docs/team-plan.md lists the fields."""
    tasks, now = state["tasks"], _time(now)
    providers, order = _providers(state), sorted(tasks)
    on = state.get("planner") != "off"
    circles = _circles(_edges(state, providers, started=False))
    waits = {i: _waits(state, tasks[i], providers) for i in order if tasks[i]["state"] != "done"}
    waits_for = {i: sorted({w["task"] for w in ws if w["task"]}) for i, ws in waits.items()}
    frees, only, parts = {}, {}, {}
    for i in order:
        if tasks[i]["state"] == "done":
            continue
        parts.setdefault(_plan(tasks[i]).get("parent"), []).append(i)
        if _busy(tasks[i]):
            continue
        for d in waits_for[i]:
            frees.setdefault(d, []).append(i)
            only[d] = only.get(d, 0) + (len(waits[i]) == 1)
    rows, ready, active = [], [], []
    for i in order:
        k = tasks[i]
        p = _plan(k)
        row = {"id": i, "title": _text(k.get("title"), 200), "state": "done", "why": "Finished", "waits_for": [], "frees": [],
               "rank": None, "for": _text(k.get("for"), 80) or None, "owner": _text(k.get("owner"), 80) or None,
               "priority": p.get("priority", "normal"), "kind": p.get("kind"), "parent": p.get("parent"),
               "overlaps": [], "draft": None, "notes": []}
        rows.append(row)
        if k["state"] == "done":
            continue
        row["frees"], notes = frees.get(i, []), row["notes"]
        if p.get("parent") and p["parent"] not in tasks:
            notes.append(f"It is a part of #{p['parent']}, which is not a task on this board")
        if parts.get(i):
            notes.append(f"Parts of it are unfinished: {_list(parts[i])}")
        for name in p.get("requires", ()):
            if len(providers.get(name, ())) > 1:
                notes.append(f"{_list(providers[name])} all provide {name}: it waits for every one of them")
        if not p.get("paths") and p.get("kind") not in READS_ONLY:
            notes.append("Its paths are unknown, so overlaps with other work can't be seen")
        if k["state"] == "blocked" or _busy(k):
            active.append(k)
            _active(row, k, waits[i], now)
            continue
        row["waits_for"] = waits_for[i]
        _open(row, state, k, waits[i], circles.get(i), providers)
        if row["state"] == "ready":
            since = max([_time(k.get("ts")), *(_time(tasks[d].get("last")) for d in _deps(state, k, providers))])
            ready.append({"row": row, "k": k, "since": since, "only": only.get(i, 0),
                          "urgency": PRIORITIES.index(row["priority"])})
    if on:
        _rank(ready, active, state.get("starts", 0), now)
    near, running = _Paths([r["k"] for r in ready] + active), {k["id"] for k in active}
    for r in ready:
        row = r["row"]
        row["overlaps"] = sorted(near.meet(r["k"]), key=lambda o: (o["task"] not in running, o["task"]))[:MAX_OVERLAPS]
        if row["overlaps"]:
            row["notes"].append("May touch the same files as " + _list([o["task"] for o in row["overlaps"]])
                                + f" ({row['overlaps'][0]['paths'][0]}): agree on who goes first, or lock the file")
    rows.sort(key=lambda r: (STATES.index(r["state"]), r["rank"] or 0, r["id"]))
    return {"version": state.get("version") or 0, "freeze": state.get("freeze"), "suggestions": on, "rows": rows}


def _active(row, k, waits, now):
    quiet = now - _time(k.get("last"))
    who = row["owner"] or "Somebody"
    done = _attempt(k).get("state")
    if k["state"] == "blocked":
        row.update(state="blocked", why=f"{who} is stuck: {_text(k.get('note')) or 'no reason given'}")
    elif done == "published":
        row.update(state="active", why=f"{who} published it; it counts as finished once it is merged")
    else:
        row.update(state="active", why=f"{who} is on it")
        if done == "uncertain":
            row["notes"].append("Nobody knows whether this work still runs")
        elif quiet > QUIET_S:
            row["notes"].append(f"No update for {_ago(quiet)}" + (f", and {_list(row['frees'])} "
                                f"wait{'s' if len(row['frees']) == 1 else ''} for it" if row["frees"] else ""))
    for w in waits:
        if w["task"] or w["unclear"]:
            row["notes"].append(f"Started all the same: {w['why']}")


def _open(row, state, k, waits, circle, providers):
    draft = _plan(k).get("draft")
    revs = _revisions(state, k, providers) if waits or draft else {}
    if draft:
        good = draft["on"] == revs
        changed = [int(i) for i in sorted({*draft["on"], *revs}, key=int) if draft["on"].get(i) != revs.get(i)]
        row["draft"] = {"spec": draft["spec"], "by": draft["by"], "valid": good, "on": dict(draft["on"])}
        row["notes"].append(f"Draft spec by {draft['by']}: {draft['spec']}" if good else
                            f"The draft spec {draft['spec']} is out of date: {_list(changed)} changed since. Write it again")
    paused = _paused(state, k)
    text = ". ".join(w["why"] for w in waits[:SHOWN]) + (f". And {len(waits) - SHOWN} more" if len(waits) > SHOWN else "")
    if circle:
        row.update(state="clarify", why=f"{_list(circle)} wait for each other: one of them has to need less")
    elif any(w["unclear"] for w in waits):
        row.update(state="clarify", why=text)
    elif paused:
        row.update(state="blocked", why=paused + (f". {text}" if text else ""))
    elif not waits:
        row.update(state="ready", why="Ready")
    elif all(w["task"] and revs.get(str(w["task"])) for w in waits):
        row.update(state="draft", why=f"{text}. That is published but not merged: only a draft spec may be written now")
    else:
        row.update(state="blocked", why=text)


def suggest(preview, free):
    """What to start with room for `free` more agents: {"start", "overlapping", "draft"}, lists of ids. `overlapping` is ready
    too, but may touch the same files as something picked or running: better after it, or once both agreed. Drafts only get
    what ready work leaves over, and never the last free place: that one is for somebody who shows up now."""
    free = max(0, free)
    state = {r["id"]: r["state"] for r in preview["rows"]}
    ready = sorted((r for r in preview["rows"] if r["rank"]), key=lambda r: r["rank"])
    start, later = [], []
    for r in ready:
        clash = any(state.get(o["task"]) in ("active", "blocked") or o["task"] in start for o in r["overlaps"])
        if clash:
            later.append(r["id"])
        elif len(start) < free:
            start.append(r["id"])
    later = later[:free - len(start)]
    drafts = [r["id"] for r in preview["rows"] if r["state"] == "draft" and not (r["draft"] or {}).get("valid")]
    left = max(0, free - len(start) - len(later) - 1) if preview["suggestions"] else 0
    return {"start": start, "overlapping": later, "draft": drafts[:left]}


def review_depth(state, k, changed, moved=()):
    """{"depth": "short" or "full", "why": [...]} from what really changed against the accepted base, not from what was
    planned. `moved`: what the base itself changed since the work began. Anything unknown means full."""
    p, why = _plan(k), []
    changed = sorted({c for c in changed if isinstance(c, str) and c})
    if not changed:
        why.append("Nothing shows what changed")
    if not p.get("paths"):
        why.append("The task never said which files it would change")
    else:
        out = [c for c in changed if not any(overlap(c, e) for e in p["paths"])]
        if out:
            why.append(f"{len(out)} changed file{'s are' if len(out) > 1 else ' is'} outside the plan, such as {_text(out[0], MAX_PATH)}")
    if len(changed) > SHORT_REVIEW_FILES:
        why.append(f"{len(changed)} files changed")
    both = sorted(set(changed) & set(moved))
    if both:
        why.append(f"The target changed the same files meanwhile, such as {_text(both[0], MAX_PATH)}")
    others = [i for i, o in sorted(state["tasks"].items()) if i != k["id"] and o["state"] != "done"]
    for name in p.get("provides", ()):
        users = [i for i in others if name in _plan(state["tasks"][i]).get("requires", ())]
        if users:
            why.append(f"{_list(users)} build{'s' if len(users) == 1 else ''} on {name}")
    near = [i for i in others if _plan(state["tasks"][i]).get("kind") not in READS_ONLY
            and any(overlap(c, e) for e in _plan(state["tasks"][i]).get("paths", ()) for c in changed)]
    if near:
        why.append(f"{_list(near)} expect{'s' if len(near) == 1 else ''} to change the same files")
    return {"depth": "full" if why else "short", "why": why or ["Few files, all as planned, and nobody else builds on them"]}


# ---------- the commands ----------

def _split(values):
    return [v for part in values for v in re.split(r"[,\s]+", part) if v]


def _numbers(values):
    return [int(v[1:] if v[0] == "#" else v) if re.fullmatch(r"#?[0-9]{1,15}", v) else v for v in _split(values)]


def _options(p, change):
    def many(name, metavar, text):
        p.add_argument(f"--{name}", dest=f"plan_{name}", action="append", metavar=metavar, help=text)
    many("needs", "3,4", "tasks that have to be finished first")
    many("paths", "PATHS", "files it expects to change, like lib/api.py,web/** (relative to the repository)")
    many("provides", "NAMES", "interfaces others can build on when it is finished, like api-schema")
    many("requires", "NAMES", "interfaces it builds on, whichever task provides them")
    many("accept", "SENTENCE", "how to tell that it is right (once per sentence)")
    p.add_argument("--parent", dest="plan_parent", metavar="ID", help="the larger task it is a part of")
    p.add_argument("--kind", dest="plan_kind", metavar="KIND", help=", ".join(KINDS))
    p.add_argument("--priority", dest="plan_priority", metavar="PRIORITY", help=", ".join(PRIORITIES))
    if change:
        p.add_argument("--draft", dest="plan_draft", metavar="FILE",
                       help="a draft spec (a file in the repository) for a task whose needs are published but not merged")


def arguments(sub, commands):
    """Add this part's commands to argparse's subparsers, and its options to the ones in `commands` (task, claim)."""
    _options(commands["task"], change=False)
    commands["claim"].add_argument("--seen", type=int, metavar="VERSION",
                                   help="refuse if the task's plan changed after this version of the board")

    def add(name, text):
        x = sub.add_parser(name, help=text, description=text)
        x.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON output")
        return x
    x = add("update", "Change a task's plan. Each option replaces what was there; \"\" clears it.")
    x.add_argument("id", type=int)
    _options(x, change=True)
    x = add("plan", "What is ready, what is blocked and why. Changes nothing (except on and off).")
    x.add_argument("what", nargs="?", default="show", choices=["show", "on", "off"],
                   help="off: no suggestions, and needs no longer hold a claim back")
    x.add_argument("--free", type=int, metavar="N", help="also say what to start with room for N more agents")
    x.add_argument("--review", type=int, metavar="ID", help="how deep the review of a published task should go")
    x.add_argument("--base", default="main", metavar="REVISION", help="the accepted base for --review (default: main)")
    x = add("freeze", "Pause new work for the whole team. Work that has started goes on.")
    x.add_argument("text", metavar="why")
    x.add_argument("--deadline", action="store_true", help="only hold back broad new work of low or normal priority")
    add("unfreeze", "Let new work start again.")


def _given(a):
    new = {}
    for f in FIELDS:
        v = getattr(a, f"plan_{f}", None)
        if v is None:
            continue
        if f == "needs":
            v = _numbers(v)
        elif f == "parent":
            v = (_numbers([v]) or [None])[0]
        elif f == "accept":
            v = [s for s in v if s.strip()]
        elif f == "paths":
            v = [s for part in v for s in map(str.strip, part.split(",")) if s]
        elif f in LISTS:
            v = _split(v)
        new[f] = v
    return new


def fields(a, ctx):
    """What this part's options add to the event of an ordinary command."""
    if a.cmd == "task":
        return _given(a)
    if a.cmd == "claim" and getattr(a, "seen", None) is not None:
        return {"seen": a.seen}
    return {}


def _fail(a, ctx, text):
    if a.json:
        ctx.out({"ok": False, "error": text}, "")
    else:
        print(f"box team {a.cmd}: {text}", file=sys.stderr)
    return 1


def _git(ctx, *args):
    """Read from the team's repository. Its config and hooks are root's (sbteam.lock_repo), and nothing here runs either."""
    r = subprocess.run(["git", "-c", f"safe.directory={ctx.repo}", "-C", ctx.repo, *args], capture_output=True, text=True,
                       errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise ValueError("the team's repository doesn't have both revisions")
    return [p for p in r.stdout.split("\0") if p]


def _review(a, ctx, state):
    k = state["tasks"].get(a.review)
    if k is None:
        return _fail(a, ctx, f"no task #{a.review}")
    commit = _published(k)
    if not commit:
        return _fail(a, ctx, f"task #{a.review} has published nothing yet")
    if not REV_RE.fullmatch(a.base) or ".." in a.base:
        return _fail(a, ctx, "the base is a branch or a commit")
    diff = ("diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv")
    try:
        base = _git(ctx, "rev-parse", "--verify", "--end-of-options", f"{a.base}^{{commit}}")[0].strip()
        res = review_depth(state, k, _git(ctx, *diff, f"{base}...{commit}", "--"), _git(ctx, *diff, f"{commit}...{base}", "--"))
    except (ValueError, IndexError, OSError, subprocess.SubprocessError) as e:
        text = str(e) if isinstance(e, ValueError) else "the team's repository can't be read"
        return _fail(a, ctx, text)
    res = {"ok": True, "task": a.review, "base": base, "commit": commit, **res}
    ctx.out(res, f"#{a.review}: {res['depth']} review\n" + "\n".join(f"  {w}" for w in res["why"]))
    return 0


HEADS = {"ready": "READY (best first; claim before working)", "clarify": "UNCLEAR (say what is meant: box team update ID ...)",
         "draft": "ONLY A DRAFT SPEC FOR NOW", "blocked": "BLOCKED", "active": "IN PROGRESS"}


def text(name, preview):
    out = [f"team {name}, plan for version {preview['version']} of the board"]
    fr = preview["freeze"]
    if fr:
        what = "New work is paused" if fr["mode"] == "freeze" else "Deadline: broad new work waits"
        out.append(f"{what}, by {fr['by']}: {fr['why'] or 'no reason given'} (box team unfreeze ends it)")
    if not preview["suggestions"]:
        out.append("Suggestions are off: needs are shown but hold nothing back (box team plan on)")
    unknown = []
    for state, head in HEADS.items():
        rows = [r for r in preview["rows"] if r["state"] == state]
        if rows:
            out.append(head + ":")
        for r in rows:
            to = f" (for {r['for']})" if r["for"] else ""
            out.append(f"  {str(r['rank']) + '. ' if r['rank'] else ''}#{r['id']} {r['title'][:90]}{to}: {r['why']}")
            for n in r["notes"]:
                if n.startswith("Its paths are unknown"):
                    unknown.append(r["id"])
                else:
                    out.append(f"      {n}")
    if unknown:
        out.append(f"Paths unknown, so overlaps can't be seen: {_list(sorted(unknown))}")
    done = sum(r["state"] == "done" for r in preview["rows"])
    out.append(f"{done} finished" if preview["rows"] else "No tasks yet (box team task \"title\")")
    return "\n".join(out)


def _show(a, ctx, now=None):
    state = ctx.state()
    if a.review is not None:
        return _review(a, ctx, state)
    preview = plan(state, time.time() if now is None else now)
    lines = text(ctx.name, preview)
    if a.free is not None:
        preview["suggest"] = s = suggest(preview, a.free)
        lines += f"\nRoom for {max(0, a.free)} more: start {_list(s['start']) if s['start'] else 'nothing'}" \
            + (f"; {_list(s['overlapping'])} may touch the same files as other work, so agree first" if s["overlapping"] else "") \
            + (f"; draft a spec for {_list(s['draft'])}" if s["draft"] else "")
    ctx.out(preview, lines)
    return 0


def _update(a, ctx):
    state, new = ctx.state(), _given(a)
    k = state["tasks"].get(a.id)
    if k is None:
        return _fail(a, ctx, f"no task #{a.id}")
    if a.plan_draft is not None:
        new["draft"] = {"spec": a.plan_draft, "on": _revisions(state, k)} if a.plan_draft.strip() else None
    if not new:
        return _fail(a, ctx, "nothing to change (box team update -h lists what a plan has)")
    # Only a change that is valid and already there may be skipped: a wrong one has to be told.
    old, same = _plan(k), True
    for f, v in new.items():
        if f == "draft":
            had = old.get("draft")
            same &= (_draft(v) == {"spec": had["spec"], "on": had["on"]}) if had and v else not had and not v
        else:
            clean, err = _field(f, v)
            same &= not err and clean == old.get(f)
    if same:
        ctx.out({"ok": True, "changed": False}, f"#{a.id} already says so, nothing changed")
        return 0
    ev = ctx.append({"type": "update", "task": a.id, "set": new, "text": "changed " + ", ".join(new)})
    owner = _text(k.get("owner"), 80)
    ctx.out({"ok": True, "changed": True, "event": ev}, f"#{a.id} updated"
            + (f" ({owner} is working on it: tell them, box team post --to {owner} ...)" if owner and owner != ctx.who
               and k["state"] != "done" else ""))
    return 0


def _freeze(a, ctx):
    was = ctx.state().get("freeze")
    mode = "deadline" if a.deadline else "freeze"
    if was and was["mode"] == mode and was["why"] == _text(a.text):
        ctx.out({"ok": True, "changed": False, "freeze": was}, "that is already so, nothing changed")
        return 0
    ev = ctx.append({"type": "freeze", "mode": mode, "text": a.text})
    ctx.out({"ok": True, "changed": True, "event": ev},
            ("new work is paused" if mode == "freeze" else "broad new work waits until the deadline is over")
            + "; work already started goes on. End it: box team unfreeze"
            + (f"\nthis replaces what {was['by']} had set: {was['why']}" if was else ""))
    return 0


def _unfreeze(a, ctx):
    was = ctx.state().get("freeze")
    if not was:
        ctx.out({"ok": True, "changed": False}, "nothing was paused")
        return 0
    ev = ctx.append({"type": "unfreeze"})
    ctx.out({"ok": True, "changed": True, "event": ev}, f"new work can start again ({was['by']} had paused it: {was['why']})")
    return 0


def _switch(a, ctx):
    if ctx.state().get("planner", "on") == a.what:
        ctx.out({"ok": True, "changed": False}, f"suggestions are already {a.what}")
        return 0
    ev = ctx.append({"type": "update", "set": {"planner": a.what}, "text": f"suggestions {a.what}"})
    ctx.out({"ok": True, "changed": True, "event": ev}, f"suggestions are {a.what} for the whole team")
    return 0


def run(a, ctx):
    """Do the command if it is this part's: its exit code. None: not mine."""
    if a.cmd not in ("plan", "update", "freeze", "unfreeze"):
        return None
    try:
        if a.cmd == "plan":
            return _show(a, ctx) if a.what == "show" else _switch(a, ctx)
        return {"update": _update, "freeze": _freeze, "unfreeze": _unfreeze}[a.cmd](a, ctx)
    except ValueError as e:
        return _fail(a, ctx, str(e))
