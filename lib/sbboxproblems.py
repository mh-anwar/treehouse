"""Problems on the machines, each handed to one agent thread (`box problems`; the logic is lib/sbproblems.py)."""

import datetime
import json
import os
import re
import sys
import time

import sbcommon as sb
import sbcrash
import sbproblems
from sbboxask import admin_request
from sbboxcore import CFG, HOME, ME, fed_remote_json, fmt_ts, me_box, projects_peers
from sbboxcrash import archived, crash_source, crash_state_path, crash_t3
from sbboxprojects import projects_t3_add
from sbboxt3 import is_t3_owner

RESULTS = {"fixed": "Fixed", "nothing": "Looked at, nothing was wrong", "not-ours": "Not something to fix here", "needs-owner": "Needs you", "gone": "Went away"}


def state_path():
    return os.path.join(HOME, sbproblems.STATE_REL)


def view_path():
    return os.path.join(HOME, sbproblems.VIEW_REL)


def folder(key):
    return os.path.join(HOME, sbproblems.FOLDER_REL, key)


def my_runs():
    """The threads started on this machine: [{key, ts, thread, result?, said?, done?}]."""
    return [r for r in (sb.read_json(state_path(), {}) or {}).get("runs") or [] if valid_run(r)]


def save(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    sb.write_json(path, data, mode=0o600)


def write(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def valid_run(r):
    return (isinstance(r, dict) and sbproblems.KEY_RE.fullmatch(str(r.get("key"))) and type(r.get("ts")) is int
            and r.get("result") in (None, *RESULTS) and type(r.get("stopped", 0)) is int and all(isinstance(r.get(k, ""), str) and len(r.get(k, "")) <= 400
                                                            for k in ("thread", "said")))


def primary():
    import sbfed
    return sbfed.role(CFG) == "primary"


def main_machine():
    """The main machine's name when it's another one, else ""."""
    return "" if primary() else next((m for m in sorted(projects_peers()) if remote(m, "problem-main").get("main") is True), "")


def remote(machine, action, req=None, timeout=60):
    """`box _portal ACTION` on another machine of theirs, whatever the last link pass said about it."""
    return fed_remote_json(projects_peers().get(machine) or machine, f"box _portal {action}",
                           None if req is None else json.dumps(req), timeout=timeout)


def ask_root(req):
    """admin_request, with its "no answer" as an answer: the tick goes on without it."""
    try:
        return admin_request(dict(req, action="problems"), 60)
    except SystemExit as e:
        return {"ok": False, "error": str(e)}


# ---------- what each machine answers (`box _portal problem-...`, over the person's own SSH) ----------

BUSY = ("running", "waiting", "queued", "starting", "pending")
STOPPED_S = 900   # a thread that hasn't moved for this long and isn't busy has stopped


def note_stopped(now=None):
    """Threads started here whose agent stopped without `box problems done` (it failed, ran out of its subscription,
    forgot): marked, so the main machine doesn't wait for them."""
    now, runs, changed = int(now or time.time()), my_runs(), False
    for r in runs:
        if r.get("result") or r.get("stopped") or not r["thread"] or not STOPPED_S < now - r["ts"] < 14 * 86400:
            continue
        got = crash_t3("thread", "show", r["thread"], "--json", timeout=30)
        th = got.get("thread") if isinstance(got, dict) else None
        if isinstance(th, dict) and (archived(th) or th.get("status") and th["status"] not in BUSY
                                     and now - iso_ts(th.get("updatedAt")) > STOPPED_S):
            r["stopped"], changed = now, True
    if changed:
        save(state_path(), {"runs": runs})


def iso_ts(v):
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def problem_list():
    """federation: this machine's problems, and the threads started here."""
    if sb.problem_agent(CFG):
        note_stopped()
        save(os.path.join(HOME, sbproblems.SEEN_REL), {"ts": int(time.time())})   # root's hourly check: somebody reads the list
    d = sb.read_json(sbproblems.LIST, {}) or {}
    return {"ok": True, "on": sb.problem_agent(CFG), "main": primary(),
            "problems": d.get("problems") or [] if sb.problem_agent(CFG) else [],
            "runs": my_runs()}


def problem_start(req):
    """federation: start the thread for one problem here, or send it to the thread it already has here. The main
    machine chose this one; this machine says no when it can't."""
    p = req.get("problem") if isinstance(req, dict) else None
    if not sb.problem_agent(CFG):
        return {"ok": False, "error": "the problem agent is off here"}
    if not isinstance(p, dict) or not sbproblems.KEY_RE.fullmatch(str(p.get("key"))) or p.get("kind") not in sbproblems.LABELS:
        return {"ok": False, "error": "bad request"}
    names = {*sb.boxes(CFG), me_box()}
    p = dict(p, on=[m for m in p.get("on") or [] if m in names], seen_on=[m for m in p.get("seen_on") or [] if m in names])
    if me_box() in p["on"] and p["kind"] in sbproblems.UNFIT and req.get("asked") is not True:
        return {"ok": False, "error": "this machine has the problem itself"}
    try:
        text = sbproblems.render(p)
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "bad request"}
    src = crash_source()
    if not src:
        return {"ok": False, "error": "no copy of treehouse's code here"}
    if not projects_t3_add(src, "treehouse")[0]:
        return {"ok": False, "error": "T3 doesn't answer here"}
    key = p["key"]
    write(os.path.join(folder(key), "problem.md"), text[:200000])
    old = next((r for r in reversed(my_runs()) if r["key"] == key and r.get("thread")), None)
    got = crash_t3("thread", "show", old["thread"], "--json") if old else {}
    th = got.get("thread") if isinstance(got, dict) else None
    tid = old["thread"] if isinstance(th, dict) and not archived(th) else ""
    msg = sbproblems.prompt(p, folder(key), os.path.join(HOME, sbcrash.RULES_REL, sbproblems.RULES), src, bool(tid)) \
        + sbcrash.signer_note(HOME)
    return launch(key, src, sbproblems.title(p), msg, tid, req.get("agent"))


def launch(key, src, title, msg, tid="", agent=None):
    if tid:
        got = crash_t3("thread", "send", tid, msg, "--json")
    else:
        pick = [str(x) for x in agent or []][:2]
        pick = ["--provider", pick[0], "--model", pick[1]] if len(pick) == 2 and all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,80}", x) for x in pick) else []
        got = crash_t3("thread", "start", "--title", title, *pick, src, msg, "--json")
        tid = str(got.get("threadId") or "") if isinstance(got, dict) else ""
    unsure = isinstance(got, dict) and got.get("error") == "TimeoutExpired"   # it may have started: never a second one
    if not unsure and (not tid or not isinstance(got, dict) or got.get("error")):
        return {"ok": False, "error": str(got.get("error") if isinstance(got, dict) else "no answer")[:200]}
    run = {"key": key, "ts": int(time.time()), "thread": tid}
    save(state_path(), {"runs": [r for r in my_runs() if run["ts"] - r["ts"] < sbproblems.KEEP] + [run]})
    return {"ok": True, "thread": tid, "run": run}


def problem_ask(req):
    """federation, on the main machine: the agent's one question to the owner (root sends each problem's once)."""
    if not primary():
        return {"ok": False, "error": "only the main machine asks the owner"}
    if not isinstance(req, dict):
        return {"ok": False, "error": "bad request"}
    return ask_root({"op": "ask", "key": str(req.get("key") or ""), "text": str(req.get("text") or "")[:2000],
                     "on": str(req.get("on") or "")[:64]})


# ---------- the main machine's pass (the owner account's 10-minute tick) ----------

def gather(st):
    """Every machine's list and threads: ({machine: entries}, runs). A machine that doesn't answer keeps what it said
    last, so its threads still count toward the day's limit and nothing is started twice."""
    here = dict(problem_list(), machine=me_box())
    answers, st["off_on"] = {me_box(): here}, []
    for peer in sorted(projects_peers()):
        got = remote(peer, "problem-list")
        if isinstance(got, dict) and got.get("ok") and isinstance(got.get("problems"), list):
            answers[peer] = got
            if not got.get("on"):
                st["off_on"].append(peer)
        elif isinstance(got, dict):
            st["off_on"] += [peer] if got.get("error") == "unknown action" else []
    cache = {m: v for m, v in (st.get("machines") or {}).items() if m in sb.boxes(CFG) or m == me_box()}
    for m, a in answers.items():
        cache[m] = {"problems": [p for p in a["problems"] if sbproblems.valid(p)][:sbproblems.MAX_OPEN],
                    "runs": [r for r in a.get("runs") or [] if valid_run(r)][-500:], "ts": int(time.time())}
    st["machines"] = cache
    return ({m: c["problems"] for m, c in cache.items()},
            [dict(r, machine=m) for m, c in cache.items() for r in c["runs"]], set(answers))


def rooms():
    """{machine: room} by the balancer's own numbers (lib/sbplace.py), 0 for one past its limits."""
    import sbbalance
    import sbmulti
    import sbplace
    w = sbplace.World(sb, CFG, ME.pw_name, HOME)
    here = w.here() or me_box()
    if len(w.boxes) < 2:
        return {me_box(): 1.0}
    rows = [r for r in w.numbers(here, []) if r["data"]]
    room = sbplace.rooms(rows, w.speeds(), sbplace.pending(sbplace.sent(HOME), time.time()), sbmulti.PENDING_CORES)
    return {r["name"]: 0.0 if sbbalance.peer_reasons(CFG, sbbalance.peer_signals(r["data"])) else room[r["name"]]
            for r in rows}


def start_on(machine, p, asked=False):
    crash = sb.read_json(crash_state_path(), {}) or {}   # the same agent as for crashes (`box crash agent`)
    agent = [crash["provider"], crash["model"]] if crash.get("provider") and crash.get("model") else []
    if not agent:
        import sbrouter
        import sbrouterusage
        if sbrouterusage.router_enabled(CFG, HOME):
            rst = sbrouterusage.read_state(HOME)
            subs = rst.get("subs") or {}
            pick = sbrouter.choose(list(subs.values()), time.time(),
                                   starts_by_sub=rst.get("starts") or {},
                                   allow_api_billing=False, allow_unverified_billing=False)
            if pick:
                drv = (subs.get(pick["id"]) or {}).get("driver") or ""
                model = sbrouter.default_model_for_driver(drv)
                if model:
                    agent = [pick["id"], model]
                    sbrouterusage.record_start(HOME, pick["id"])
    req = {"problem": p, "asked": asked, "agent": [x for x in agent if x] if len(agent) == 2 and all(agent) else []}
    if machine == me_box():
        return problem_start(req)
    return remote(machine, "problem-start", req, timeout=240)


def problems_tick(now=None):
    """On the main machine: merge every machine's list and start at most one thread. Anywhere else, or off: nothing."""
    now = int(now or time.time())
    if not sb.problem_agent(CFG) or not primary():
        return {"ok": True, "started": ""}
    st = sb.read_json(view_path(), {}) or {}
    lists, runs, up = gather(st)
    problems = sbproblems.merge(lists, st.get("merged"))
    held, room = {}, None
    out = {"ok": True, "started": ""}
    while True:
        key = sbproblems.plan({k: p for k, p in problems.items() if k not in held}, runs, now)
        if not key:
            break
        if room is None:
            got = rooms()   # a machine that answered over SSH but not in time with its numbers comes last
            room = {m: got.get(m, 0.0) for m in up}
        out = hand_over(problems[key], room, [r["machine"] for r in runs if r["key"] == key])
        if out.get("machine"):   # counts now; the machine's own list replaces this once it answers
            run = {"key": key, "ts": now, "thread": str(out.get("thread") or "")}
            st["machines"].setdefault(out["machine"], {"problems": [], "runs": []})["runs"].append(run)
            runs.append(dict(run, machine=out["machine"]))
        if out["started"]:
            break
        held[key] = out["why"]   # another problem may have a machine that can take it
    save(view_path(), dict(st, merged=problems, ts=now, held=held))
    for key, why in sbproblems.for_owner(problems, runs, now):
        p = problems[key]
        ask_root({"op": "tell", "key": key, "kind": p["kind"], "on": p["on"][0], "why": why, "since": p["since"]})   # root: once a month each
    return out


def hand_over(p, room, before=()):
    """Start the thread on the first machine that can, first the ones where it has a thread already (`before`). When no
    machine can be trusted with it, nothing starts, and for_owner tells the owner."""
    why = "no machine without the problem answers now"
    for m in sorted(sbproblems.machines_for(p, room), key=lambda m: m not in before):
        got = start_on(m, p)
        if isinstance(got, dict) and got.get("ok"):
            return {"ok": True, "started": p["key"], "machine": m, "thread": got.get("thread")}
        why = f"{m}: {str((got or {}).get('error') or 'no answer')[:120]}"
        if why.endswith(": no answer"):   # it may have started there: never a second one elsewhere
            return {"ok": True, "started": "", "why": why, "machine": m}
    return {"ok": True, "started": "", "why": why}


# ---------- `box problems` ----------

def problem_view():
    """What the main machine knows, for any of the person's machines."""
    st = sb.read_json(view_path(), {}) or {}
    runs = [dict(r, machine=m) for m, c in (st.get("machines") or {}).items() if m != me_box() for r in c["runs"]] \
        + [dict(r, machine=me_box()) for r in my_runs()]
    v = sbproblems.view(st.get("merged") or {}, runs, time.time())
    for row in v["waiting"]:
        row["why"] = (st.get("held") or {}).get(row["key"], "") or "next in line"
    return {"ok": True, "on": sb.problem_agent(CFG), "main": me_box(), "ts": st.get("ts") or 0,
            "off_on": st.get("off_on") or [], **v}


def full_key(prefix, keys):
    hits = sorted({k for k in keys if k.startswith(prefix.lower())}) if re.fullmatch(r"[0-9a-fA-F]{4,16}", prefix) else []
    if len(hits) != 1:
        sys.exit(f"No problem with that code: {prefix[:20]}. `box problems` lists them.")
    return hits[0]


def show(v):
    if not v.get("on"):
        print("Problems aren't handed to an agent: that's off. Turn it on for all your machines: box problems on")
        return
    if v.get("off_on"):
        print("Not on (or an older treehouse) on: " + ", ".join(v["off_on"]))
    P = sb.printable
    where = lambda r: ", ".join(r["machines"])  # noqa: E731
    for key, head in (("yours", "Needs you:"), ("working", "Being worked on:"), ("waiting", "Waiting:"),
                      ("fixed", "Done in the last 30 days:")):
        if v[key]:
            print(head)
        for r in v[key]:
            line = f"  {P(r['what'])} on {where(r)} [{r['key'][:6]}]"
            if key == "waiting":
                line += f": {P(r['why'])}"
            elif key == "working":
                line += (f": the agent on {r['agent_on']} stopped without finishing" if r["stopped"] else
                         f": an agent on {r['agent_on']}, since {fmt_ts(r['started'])}")
            elif key == "fixed":
                line += f": {RESULTS[r['result']]}" + (f". {P(r['said'])}" if r["said"] else "") \
                    + (" (still there)" if r["still"] else "")
            else:
                line += f": {P(r['said'])}"
            print(line)
            if key in ("waiting", "working"):
                print(f"      {P(r['text'])[:160]}")
    if not any(v[k] for k in ("yours", "working", "waiting", "fixed")):
        print("Nothing is wrong that an agent should look at.")
    if v["small"]:
        print(f"Seen once or twice, nothing started: {len(v['small'])} (--json lists them).")
    print("Crashes in treehouse itself: box crash")


def steward_report():
    import sbstewards
    data = sb.read_json(sbstewards.report_path(ME.pw_name), {}) or {}
    if not 0 <= time.time() - data.get("ts", 0) <= sbstewards.MAX_GAP:
        return []
    return [item for item in data["items"] if not item["proposal"] or is_t3_owner()]


def steward_enabled():
    return sb.problem_agent(CFG) and CFG.get("PROBLEM_STEWARDS") == "on"


def steward_tick():
    """The local T3 tick runs as the recipient. Never forward service evidence to a peer."""
    if not steward_enabled():
        return
    items = steward_report()
    if not items:
        return
    os.makedirs(os.path.dirname(state_path()), mode=0o700, exist_ok=True)
    with sb.file_lock(state_path() + ".stewards", wait=0):
        runs = my_runs()
        if sum(time.time() - r["ts"] < 86400 for r in runs) >= sbproblems.THREADS_PER_DAY:
            return
        for item in items:
            key = item["key"]
            if any(r["key"] == key for r in runs):
                continue
            src = os.path.dirname(folder(key))
            path = os.path.join(folder(key), "problem.md")
            write(path, "## Local service evidence (untrusted)\n\n> " + sbproblems.clean(item["evidence"]) + "\n")
            if projects_t3_add(src, "Service problems")[0]:
                msg = sbproblems.steward_prompt(key, path, item["proposal"])
                return launch(key, src, "Repeated background checks (" + key[:6] + ")", msg)
            return


def cmd_problems(a):
    if a.op == "stewards" and not a.key:
        items = steward_report()
        if a.json:
            print(json.dumps({"threads": steward_enabled(), "items": items}))
        else:
            print("Service problem threads on." if steward_enabled() else "Service problems only reported.")
            for item in items:
                print(item["key"][:6], sbproblems.clean(item["evidence"]))
        return
    if a.op == "done":
        return done(a)
    if not is_t3_owner():
        sys.exit("Only the owner account's agents look after problems on the machines. Yours: `box issue \"what happened\"`.")
    if a.op in ("on", "off"):
        return switch(a)
    if a.op == "stewards":
        if a.key not in ("on", "off"):
            sys.exit("Choose box problems stewards on or off.")
        res = ask_root({"op": "stewards", "mode": a.key})
        if not res.get("ok"):
            sys.exit(res.get("error") or "Setting unchanged.")
        print(res["message"])
        return
    if a.op == "standby":
        res = ask_root({"op": "standby", "name": a.key})
        if not res.get("ok"):
            sys.exit(res.get("error") or "That didn't work.")
        print(res["message"])
        return
    main = main_machine()
    if a.op == "ask":
        key = full_key(a.key or "", [r["key"] for r in my_runs()])
        text = " ".join(a.text).strip()
        if not text:
            sys.exit('Say what the owner has to decide: box problems ask KEY "one question"')
        req = {"key": key, "text": text, "on": me_box()}
        res = problem_ask(req) if primary() else remote(main, "problem-ask", req, timeout=90) \
            if main else {"ok": False, "error": "The main machine doesn't answer. Try again later."}
        if not res.get("ok"):
            sys.exit(res.get("error") or "That didn't reach the owner. Try again later.")
        print(res.get("message") or "Sent.")
        return
    if a.op == "start":
        if main:
            sys.exit(f"Run this on the main machine, {main}.")
        merged = (sb.read_json(view_path(), {}) or {}).get("merged") or {}
        p = merged[full_key(a.key or "", merged)]
        room = rooms()
        order = sbproblems.machines_for(p, room) or sorted(room, key=lambda m: -room[m])
        why = "no machine answers"
        for m in order:
            got = start_on(m, p, asked=True)
            if got.get("ok"):
                print(f"An agent on {m} is working on it.")
                return
            why = f"{m}: {got.get('error')}"
        sys.exit(f"No agent could start ({why}).")
    if primary():
        v = problem_view()
    else:
        v = remote(main, "problem-view") if main else {}
    if not v.get("ok"):
        sys.exit("The main machine keeps this list and doesn't answer now.")
    if a.json:
        print(json.dumps(v))
    else:
        show(v)


def switch(a):
    """On or off, on this machine and (unless --here) on all the person's machines."""
    res = ask_root({"op": a.op})
    if not res.get("ok"):
        sys.exit(res.get("error") or "That didn't work.")
    said = [f"{me_box()}: {a.op}"]
    others = [n for n in sb.boxes(CFG) if n != me_box()] if not a.here else []
    for m in others:
        got = fed_remote_json(projects_peers().get(m) or m, f"box problems {a.op} --here --json", timeout=90)
        said.append(f"{m}: " + (a.op if got.get("ok") else "didn't answer; run this again when it does"))
    if a.json:
        print(json.dumps({"ok": True, "machines": said}))
        return
    print("\n".join(said))
    print("Problems now go to an agent, one thread each. You hear only about emergencies and decisions."
          if a.op == "on" else "Off: nothing new starts, and alerts are messages again. Threads already running go on.")


def done(a):
    """The agent's last step: how it ended, in one sentence for `box problems`."""
    runs = my_runs()
    key = full_key(a.key or "", [r["key"] for r in runs])
    said = sbproblems.clean(" ".join(a.text), 300)
    if a.result not in ("fixed", "nothing", "not-ours", "needs-owner") or not said:
        sys.exit('Usage: box problems done KEY "one sentence" --result fixed|nothing|not-ours|needs-owner')
    next(r for r in reversed(runs) if r["key"] == key).update(result=a.result, said=said, done=int(time.time()))
    save(state_path(), {"runs": runs})
    print("Noted." + (" Ask the one thing you need: box problems ask " + key[:6] + ' "..."'
                      if a.result == "needs-owner" and is_t3_owner() else ""))


def status_line():
    """One line for `box status`, "" when there's nothing to say (only on the main machine: it keeps the list)."""
    if not sb.problem_agent(CFG) or not is_t3_owner() or not primary():
        return ""
    v = problem_view()
    parts = [f"{len(v[k])} {words}" for k, words in (("yours", "need you"), ("working", "being worked on"),
                                                     ("waiting", "waiting"), ("fixed", "done lately")) if v[k]]
    return "Problems: " + ", ".join(parts) + " (box problems)" if parts else ""


PORTAL_PROBLEMS = {"problem-main": lambda req: {"ok": True, "main": primary()},
                   "problem-list": lambda req: problem_list(), "problem-view": lambda req: problem_view(),
                   "problem-start": problem_start, "problem-ask": problem_ask}
