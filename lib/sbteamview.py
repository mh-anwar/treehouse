"""What the dashboard shows of a person's team work (docs/team-work.md): `box _portal team-work`, run as that person.

Only reads, and only a summary leaves: at most ROWS tasks per team, every text short, MAX_BYTES in all. A board is written
by teammates' agents (and by hand): nothing in it may raise, block or grow the answer. The parts behind the board (plan,
attempts, merging, review) may be missing or empty: what isn't there is left out. lib/sbwebteam.py makes the cards."""

import json
import math
import os
import stat

import sbcommon as sb
import sbteam

ROWS = 10                   # tasks shown per team; the rest are counted
TEAMS = 5
GROUPS = ("need", "active", "blocked", "ready", "done")     # in the order they are shown
FIRST = {"need": 5, "active": 2, "blocked": 1, "ready": 1, "done": 1}      # places each group gets before any gets more
LATELY = 3 * 86400          # finished longer ago than this isn't news
BOARD_MAX = 48 << 20
MAX_BYTES = 64 << 10
TITLE, WHY, NAME = 120, 240, 60
PLACED, PLACED_FOR = 5, 7 * 86400
STAGES = ("build", "test", "review", "integrate")
MERGE_LISTS = ("queue", "entries", "items", "tasks")
PLAN_GROUP = {"ready": "ready", "blocked": "blocked", "draft": "blocked", "clarify": "need", "active": "active",
              "done": "done"}
TASK_GROUP = {"open": "ready", "claimed": "active", "blocked": "blocked", "done": "done"}


def short(x, n):
    """Someone else's text as one short printable line ("" for anything that isn't text)."""
    if isinstance(x, (list, tuple)):
        x = "; ".join(str(i.get("why") or "") if isinstance(i, dict) else str(i) for i in x[:4])
    if not isinstance(x, (str, int, float)) or isinstance(x, bool):
        return ""
    x = sb.printable(" ".join(str(x)[:n * 8].split()))
    return x if len(x) <= n else x[:n - 1].rstrip() + "…"


def when(x):
    """A time from the board, or 0: a hand-made line can say anything, NaN and infinity included."""
    ok = isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and 0 < x < 1e11
    return x if ok else 0


def number(x):
    return len(x) if isinstance(x, (list, tuple, set, dict)) else int(when(x))


def _board(tdir):
    """The board's events. Never waits: a teammate can put a pipe or a link in the file's place."""
    fd = os.open(os.path.join(tdir, sbteam.BOARD), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > BOARD_MAX:
            raise ValueError("not a board this page can read")
        data = f.read(BOARD_MAX)
    out = []
    for line in data[:data.rfind(b"\n") + 1].splitlines():
        try:
            ev = sbteam._parse(line)
        except RecursionError:
            continue
        if not ev or not isinstance(ev.get("type"), str) or not isinstance(ev.get("task", 0), int):
            continue
        for k in ("by", "as", "to", "text", "path"):
            if k in ev and not isinstance(ev[k], str):
                del ev[k]
        ev["ts"] = when(ev.get("ts"))
        out.append(ev)
    return out


def _part(module, name, *args):
    """A part's own answer, or None while it doesn't have one."""
    fn = getattr(module, name, None)
    try:
        return fn(*args) if fn else None
    except Exception:  # noqa: BLE001 - one part's trouble with a board hides that part, not the page
        return None


def _attempts(k, now):
    """{stage: its newest attempt}, an expired one as "uncertain"."""
    out = {}
    for a in k.get("attempts") if isinstance(k.get("attempts"), list) else []:
        if isinstance(a, dict) and a.get("stage") in STAGES and a.get("state") != "superseded":
            late = a.get("state") == "running" and 0 < when(a.get("until")) < now
            out[a["stage"]] = {**a, "state": "uncertain"} if late else a
    return out


def _task(k, plan, tasks, now):
    """One row: {"id", "title", "group", "why", ...}. `need` says what a person has to look at."""
    state = str(plan.get("state") or "")
    group = PLAN_GROUP.get(state) or TASK_GROUP.get(k.get("state"), "ready")
    if k.get("state") in ("done", "blocked"):
        group = k["state"]
    row = {"id": k["id"], "title": short(k.get("title"), TITLE), "who": short(k.get("owner"), NAME),
           "for": short(k.get("for"), NAME), "ts": when(k.get("last")), "why": short(plan.get("why"), WHY)}
    if group == "need":
        row["need"] = "clarify"
    if group == "done":
        return {**row, "group": group, "why": short(k.get("result"), WHY)}
    if k.get("state") == "blocked":
        row["why"] = short(k.get("note"), WHY) or row["why"]
    tries = _attempts(k, now)
    for stage in STAGES:
        a = tries.get(stage)
        if a and a.get("state") in ("uncertain", "failed"):
            return {**row, "group": "need", "need": a["state"], "stage": stage, "why": "",
                    "who": short(a.get("who"), NAME) or row["who"], "ts": when(a.get("last")) or row["ts"]}
        if a and a.get("state") == "running":
            group, row["stage"], row["who"] = "active", stage, short(a.get("who"), NAME) or row["who"]
    build = _part(sbteam.sbteamattempt, "published", k)
    if isinstance(build, str) and build and "stage" not in row:
        said = "not-needed"
        if _part(sbteam.sbteamreview, "needed", k):
            said = _part(sbteam.sbteamreview, "verdict", k, build, _part(sbteam.sbteamattempt, "published", k, "test") or "")
        if said == "failed":
            return {**row, "group": "need", "need": "review", "why": ""}
        group, row["stage"], row["why"] = "active", "to-review" if said == "waiting" else "to-merge", ""
    if group == "blocked":
        ids = plan.get("waits_for") if isinstance(plan.get("waits_for"), (list, tuple)) else []
        ids = [i.get("task") if isinstance(i, dict) else i for i in ids]
        ids = [i for i in ids if isinstance(i, int) and i in tasks]
        row["waits"] = [{"id": i, "title": short(tasks[i].get("title"), 60)} for i in ids[:3]]
        row["waits_more"] = max(0, len(ids) - 3)
        row["draft"] = state == "draft"
    if group == "ready":
        row["frees"] = number(plan.get("frees"))
    return {**row, "group": group}


def _pick(rows, user):
    """At most ROWS of them: some of every group first, then by group. The person's own come first in a group."""
    mine = lambda r: user in (r["who"].split("/")[0], r["for"].split("/")[0])  # noqa: E731
    groups = {g: [r for r in rows if r["group"] == g] for g in GROUPS}
    for g, rs in groups.items():
        if g in ("active", "done"):
            rs.sort(key=lambda r: -r["ts"])
        if g != "done":
            rs.sort(key=lambda r: not mine(r))
    take = {g: min(FIRST[g], len(rs)) for g, rs in groups.items()}
    for g in GROUPS:
        take[g] += min(len(groups[g]) - take[g], ROWS - sum(take.values()))
    return [r for g in GROUPS for r in groups[g][:take[g]]], {g: len(rs) for g, rs in groups.items()}


def _merge(m):
    """The merge queue in numbers: {state: how many}."""
    if isinstance(m, dict):
        m = next((m[k] for k in MERGE_LISTS if isinstance(m.get(k), (list, dict))), m)
    out = {}
    for x in (m.values() if isinstance(m, dict) else m if isinstance(m, list) else ()):
        s = short(x.get("state"), 20) if isinstance(x, dict) else ""
        if s and (s in out or len(out) < 12):
            out[s] = out.get(s, 0) + 1
    return out


def team(name, tdir, user, now):
    state = sbteam.fold(_board(tdir))
    plan = _part(sbteam.sbteamplan, "plan", state, now)
    plan = plan if isinstance(plan, dict) else {}
    rows = plan.get("rows") if isinstance(plan.get("rows"), list) else []
    order = {r["id"]: (n, r) for n, r in enumerate(rows) if isinstance(r, dict) and isinstance(r.get("id"), int)}
    tasks = sorted((k for k in state["tasks"].values()
                    if k.get("state") != "done" or now - when(k.get("last")) < LATELY),
                   key=lambda k: order.get(k["id"], (len(rows),))[0])
    shown, counts = _pick([_task(k, order.get(k["id"], (0, {}))[1], state["tasks"], now) for k in tasks], user)
    freeze = state.get("freeze") or plan.get("freeze")
    return {"team": name, "tasks": shown, "counts": counts, "merge": _merge(state.get("merge")),
            "freeze": {"mode": "deadline" if freeze.get("mode") == "deadline" else "freeze", "why": short(freeze.get("why"), WHY),
                       "by": short(freeze.get("by"), NAME), "ts": when(freeze.get("ts"))} if isinstance(freeze, dict) else None}


def checks(snap, uid, now, own=None):
    """Why this account's own check waits: its oldest one, and only totals about the others. None when none waits.
    own: this account's rows, which the queue keeps apart from the public totals (an older queue lists everybody's)."""
    if not isinstance(snap, dict) or now - when(snap.get("ts")) > 60 or not number(snap.get("slots")):
        return None

    def rows(key):
        return [r for r in snap.get(key) or [] if isinstance(r, dict)]
    if isinstance(snap.get("running"), list):
        mine, running = [r for r in rows("waiting") if r.get("uid") == uid], sum(r.get("uid") == uid for r in rows("running"))
        total = len(rows("running")), len(rows("waiting"))
    else:
        own = own if isinstance(own, dict) else {}
        mine, running = ([r for r in own.get(k) or [] if isinstance(r, dict)] for k in ("waiting", "running"))
        running, total = len(running), (int(number(snap.get("running"))), int(number(snap.get("waiting"))))
    if not mine:
        return None
    first = max(mine, key=lambda r: when(r.get("for_s")))
    return {"what": short(first.get("what"), 40), "for_s": int(when(first.get("for_s"))), "mine": len(mine), "running": running,
            "slots": number(snap["slots"]), "holding": number(snap.get("holding")),
            "others_running": max(0, total[0] - running), "others_waiting": max(0, total[1] - len(mine))}


def placements(log, now):
    """Where this account's latest agent sessions started, newest first, and why the other machines weren't chosen."""
    import sbplace
    out = []
    for e in reversed(log):
        if now - e["ts"] > PLACED_FOR or len(out) >= PLACED:
            break
        if e.get("tool") not in sbplace.TOOLS or e.get("asked") or e.get("duplicate") or not e.get("to"):
            continue
        no = e.get("rejected") if isinstance(e.get("rejected"), dict) else {}
        out.append({"ts": e["ts"], "title": short(e.get("title"), 80), "to": short(e["to"], NAME), "from": short(e.get("from"), NAME),
                    "why": short(e.get("why"), WHY),
                    "rejected": {short(n, NAME): short(w, 100) for n, w in sorted(no.items())[:6]}})
    return out


def answer(cfg, user, uid, home, now):
    """{"ok", "teams": [...], "more_teams", "checks", "placements"}; only {"ok", "teams": []} without a team."""
    names = sbteam.my_teams(cfg)
    out = {"ok": True, "teams": []}
    if not names:
        return out
    for n in names[:TEAMS]:
        try:
            out["teams"].append(team(n, os.path.join(sbteam.teams_dir(cfg), n), user, now))
        except Exception:  # noqa: BLE001 - one unreadable board must not hide the others
            out["teams"].append({"team": n, "error": True})
    import sbcheckq
    import sbplace
    out["checks"] = checks(sbcheckq.read_state(), uid, now, sbcheckq.my_state())
    out["placements"] = placements(sbplace.read_log(home), now)
    while len(json.dumps(out)) > MAX_BYTES and out["teams"]:
        out["teams"].pop()
    out["more_teams"] = len(names) - len(out["teams"])
    return out
