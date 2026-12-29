"""What a person sees of their team's work (Home) and where their agent sessions started (Machines): lib/sharedbox-web.

Only shows; `box _portal team-work` (lib/sbteamview.py) made the summary. Teammates' agents wrote the titles and reasons, so
they are escaped, never a link, and never part of a sentence offered for copying: that names a task by its number."""

import html
import os
import re
import sys

import sbteam
from sbwebcore import CFG
from sbwebhtml import ago_text, card_head, plural

STATE = {"need": ("Needs a decision", "warn"), "active": ("Working", "ok"), "blocked": ("Blocked", "bad"),
         "ready": ("Ready", ""), "done": ("Finished", "")}
STAGE = {"build": "", "test": "testing", "review": "reviewing", "integrate": "merging", "to-review": "waiting for its review",
         "to-merge": "built, not merged yet"}
COUNT = {"need": "waiting for a decision", "active": "being worked on", "blocked": "blocked", "ready": "ready",
         "done": "finished in the last 3 days"}
MERGE = {"queued": "waiting", "pending": "waiting", "waiting": "waiting", "ready": "waiting", "checking": "being checked",
         "testing": "being checked", "running": "being checked", "merging": "being merged", "landing": "being merged",
         "failed": "failed", "conflict": "in conflict", "held": "on hold", "blocked": "on hold"}
MERGE_OVER = ("landed", "merged", "done", "accepted", "dropped", "removed", "superseded")
# what to say about a machine a session didn't go to (the reasons of lib/sbplace.py; others are shown as they are)
NOT_THERE = {"no worker information": "it didn't say what it can run", "the T3 link changed": "its T3 link changed",
             "worker information is being refreshed": "its information was being refreshed",
             "incompatible billing": "its AI account is billed in another way",
             "no saved sign-in": "no AI account signed in there",
             "another provider is needed": "it has no AI account for that model",
             "the plan or model is unavailable": "its AI account can't use that model right now",
             "no recent sign-in check": "its AI sign-in wasn't checked lately"}
E = html.escape


def has_teams():
    """Is there any team on this machine? Most have none, and then nobody's page asks for one."""
    try:
        return bool(os.listdir(sbteam.teams_dir(CFG)))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def person(who, names):
    """"alice/t3:0f3a" on a board -> "Alice's agent", "alice/api" -> "Alice's agent api"."""
    user, _, label = str(who or "").partition("/")
    name = str(names.get(user) or user)
    return name + ("" if not label else "'s agent" + ("" if label.startswith("t3:") else f" {label}"))


def ask_agent(team, r):
    """The exact sentence for this person's agent. Only the team's name and the task's number: never text from the board."""
    task = f"task {int(r['id'])} of team {team}"
    return {"uncertain": f"Look at {task}: its agent went quiet. Find out what is already done, then ask me whether to go on "
                         "from there or start again.",
            "failed": f"The last try at {task} failed. Find out why, then ask me whether to try again or change the task.",
            "review": f"The work on {task} didn't pass its review. Read what is wrong, then ask me whether to fix it or drop it.",
            "clarify": f"Something about {task} isn't clear enough to start. Read it on the board, ask me what is missing, then "
                       "write my answer in the task."}.get(r.get("need"), f"Look at {task} and tell me what I have to decide.")


def _happening(r, who):
    """(what this row says under its title, whether the board's own words belong behind it)"""
    ago = ago_text(r["ts"]) if r.get("ts") else ""
    whose = who or "Its agent"
    g = r["group"]
    if g == "need":
        return {"uncertain": f"{whose} went quiet" + (f", last sign {ago}" if ago else "") + ". It may be finished or stuck.",
                "failed": f"The last try failed{' ' + ago if ago else ''}" + (f" ({who})" if who else "") + ".",
                "review": "It didn't pass its review.",
                "clarify": "It isn't clear enough to start."}.get(r.get("need"), "")
    if g == "active":
        doing = STAGE.get(r.get("stage"), "")
        return ", ".join(x for x in (who, doing, f"last update {ago}" if ago else "") if x)
    if g == "blocked":
        waits = [f"{w['id']} ({w['title']})" for w in r.get("waits") or []]
        if not waits:
            return f"{who} says: {r['why']}" if who and r.get("why") else who or r.get("why") or ""
        more = f" and {r['waits_more']} more" if r.get("waits_more") else ""
        return f"Waits for task {', '.join(waits)}{more}." + (" A draft may be written." if r.get("draft") else "")
    if g == "ready":
        return ". ".join(x for x in (f"For {who}" if who else "", f"{plural(r['frees'], 'task')} can start after it"
                                     if r.get("frees") else "") if x)
    return ", ".join(x for x in (who, ago) if x)


def _row(team, r, names, n):
    label, cls = STATE[r["group"]]
    said = _happening(r, person(r.get("who") or (r.get("for") if r["group"] == "ready" else ""), names))
    said = said[:1].upper() + said[1:]
    why = r.get("why") or ""
    if r["group"] == "blocked":     # said above, with whose words they are; or the tasks it waits for say it
        why = ""
    out = (f"<li><span class='k'><span class='pill {cls}'>{label}</span></span><span class='d'>{E(r['title'] or 'No title')} "
           f"<span class='sub'>task {int(r['id'])}</span>"
           + (f"<div class='sub'>{E(said)}</div>" if said else "") + (f"<div class='sub'>{E(why)}</div>" if why else ""))
    if r["group"] == "need":
        text = E(ask_agent(team, r))
        return (out + f"<div>Tell your agent: “{text}”</div><div class='acts'><input type='hidden' id='tw-{n}' value='{text}'>"
                f"<button type='button' class='sm' data-copy='tw-{n}' aria-label='Copy the sentence for task {int(r['id'])}'>Copy"
                "</button></div></span></li>")
    return out + "</span></li>"


def merge_line(merge):
    """The merge queue in one line ("" with nothing in it)."""
    n = {}
    for s, c in (merge or {}).items():
        if s not in MERGE_OVER:
            word = MERGE.get(s, "in another state")
            n[word] = n.get(word, 0) + int(c)
    return "Merge queue: " + ", ".join(f"{c} {w}" for w, c in n.items()) + "." if n else ""


def freeze_line(f, names):
    if not f:
        return ""
    head = ("Only small new work starts until the deadline" if f["mode"] == "deadline" else
            "New work is frozen: nobody starts another task, what is being worked on goes on")
    by = ", ".join(x for x in (person(f.get("by"), names), ago_text(f["ts"]) if f.get("ts") else "") if x)
    return (f"<div class='note'><span class='dot warn'></span><p><b>{head}.</b> {E(f.get('why') or 'No reason was given.')}"
            + (f" <span class='sub'>({E(by)})</span>" if by else "") + "</p></div>")


def checks_line(c):
    """Why this account's own check waits; the others only as totals."""
    if not c:
        return ""
    free = c["slots"] - c["holding"]
    why = (f"all {c['slots']} places for checks on this machine are taken" if free <= 0 else
           f"{free} of the {c['slots']} places for checks on this machine {'is' if free == 1 else 'are'} free, too few for the next one")
    mins = c["for_s"] // 60
    what = "Your check" + (f" ({c['what']})" if c["what"] else "") + (
        f" and {c['mine'] - 1} more have waited up to" if c["mine"] > 1 else " has waited")
    return (f"<p class='sub'><b>{E(what)} {f'{mins} min' if mins else 'less than a minute'}</b>: {why}. "
            f"Running: {c['running']} of yours, {c['others_running']} of other people's. "
            f"Also waiting: {c['others_waiting']} of other people's. It starts by itself.</p>")


def _team(t, names, n):
    out = [f"<h3>{E(t['team'])}</h3>"]
    if t.get("error"):
        return out[0] + "<p class='sub'>This team's board can't be read right now. Ask your agent to look at it.</p>"
    out.append(freeze_line(t.get("freeze"), names))
    rows = t.get("tasks") or []
    if rows:
        out.append("<ul class='rows'>" + "".join(_row(t["team"], r, names, f"{n}-{i}") for i, r in enumerate(rows)) + "</ul>")
    else:
        out.append("<p class='sub'>No open tasks. Ask your agent to put the next piece of work on the team's board.</p>")
    left = {g: c - sum(r["group"] == g for r in rows) for g, c in (t.get("counts") or {}).items()}
    left = [f"{c} {COUNT[g]}" for g, c in left.items() if g in COUNT and c > 0]
    foot = " ".join(x for x in ("Not shown: " + ", ".join(left) + "." if left else "", merge_line(t.get("merge"))) if x)
    return "".join(out) + (f"<p class='sub' style='margin-top:16px'>{E(foot)}</p>" if foot else "")


def _safe(what, make):
    try:
        return make()
    except Exception as ex:  # noqa: BLE001 - never in the way of the page; only the type: the text is a team's
        print(f"{what}: {type(ex).__name__}", file=sys.stderr, flush=True)
        return ""


def team_work_card(work, names):
    """Home's "Team work": each team's tasks, what needs a decision first. "" for a person without a team."""
    teams = [t for t in (work or {}).get("teams") or [] if isinstance(t, dict) and sbteam.NAME_RE.match(str(t.get("team")))]
    if not teams:
        return ""
    return _safe("team work", lambda: card_head("team-work", "Team work") + "".join(
        _team(t, names, n) for n, t in enumerate(teams)) + (
        f"<p class='sub'>And {plural(int(work['more_teams']), 'more team')}.</p>" if work.get("more_teams") else "")
        + checks_line(work.get("checks")) + "</section></div>")


def _place(p):
    moved = p["to"] != p["from"]
    why = re.sub(r"^room [\d.-]+ there, [\d.-]+ here", "It had more room", p.get("why") or "")
    no = "; ".join(f"{m}: {NOT_THERE.get(w, w)}" for m, w in (p.get("rejected") or {}).items())
    return (f"<li>{E(p['title'] or 'Agent session')} <span class='sub'>{E(ago_text(p['ts']))}</span><div class='sub'>"
            f"{'Started on' if moved else 'Stayed on'} <b>{E(p['to'])}</b>. {E(why[:1].upper() + why[1:])}{'.' if why else ''}</div>"
            + (f"<div class='sub'>Not chosen: {E(no)}.</div>" if no else "") + "</li>")


def placements_card(work):
    """The Machines tab: where this person's latest agent sessions started, and why not on another machine."""
    rows = (work or {}).get("placements") or []
    if not rows or not (work or {}).get("teams"):
        return ""
    return _safe("placements", lambda: card_head("placements", "Where your agent sessions started")
                 + "<ul class='ev'>" + "".join(_place(p) for p in rows) + "</ul></section></div>")
