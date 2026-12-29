"""What a portable task needs, and which machines have it. Pure: facts in, reasons out (lib/sbplace.py does the asking).

An agent writes what its task needs into the task text, because T3's tools have no field for it:

    ```treehouse-needs
    project: github.com/ada/shop
    commit: 0123456789abcdef0123456789abcdef01234567
    tools: node >=22 <25, ffmpeg
    isolation: worktree
    provider: codex
    model: some-model
    ```

Every line is optional. `box balance --explain` takes the same as options. `attempt: 2` changes nothing but the text, so
that a second start with the same task isn't taken for a repeat of the first.

Each thing a machine is checked for is one of
  ok        it is so, by recent evidence
  no        it isn't
  unknown   nothing recent says so
and a machine is refused with any "no", unknown with any "unknown", else eligible. A program being installed, a sign-in being
stored and the provider having confirmed it are three checks, because each has another remedy. Reasons never name an
account, and never repeat what a provider answered.
"""

import hashlib
import json
import re

BLOCK_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*treehouse-needs[ \t]*\r?\n(.*?)^[ \t]*\1[ \t]*$", re.S | re.M)
OPEN_RE = re.compile(r"^[ \t]*(?:`{3,}|~{3,})[ \t]*treehouse-needs\b", re.M)
FIELDS = ("project", "commit", "tools", "isolation", "provider", "model", "attempt")
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9.-]*(?::\d+)?(?:/[\w.~-]+)+", re.I)
COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TOOL_RE = re.compile(r"([A-Za-z0-9][\w.+-]{0,40})\s*(.*)")
SPEC_RE = re.compile(r"(>=|<=|==|=|>|<)?\s*v?(\d+(?:\.\d+)*)")
WORD_RE = re.compile(r"[\w.:/+@-]{1,128}")
MAX_TOOLS = 12
DRIVERS = {"claude": "claudeAgent", "claudeagent": "claudeAgent", "codex": "codex", "chatgpt": "codex",
           "antigravity": "antigravity", "gemini": "antigravity"}
PROGRAMS = {"claudeAgent": ("claude", "Claude Code"), "codex": ("codex", "Codex"), "antigravity": ("agy", "Antigravity")}
SAME_RESET = 120         # seconds: two readings of one allowance name the same reset
READING_MAX = 3600       # an older usage reading proves nothing about whose it is
WORDS = {"ok": "eligible", "no": "refused", "unknown": "unknown"}


class Unclear(ValueError):
    """The needs can't be read; the text says what to write."""


# ---------- what is asked for ----------

def needs(project="", commit="", tools=(), isolation="", provider="", model="", shell=False, key=str.lower):
    """The checked needs. key: how a repository address becomes the project's identity (sbplace.repo_key)."""
    out = {"project": "", "commit": str(commit or "").strip().lower(), "tools": [], "isolation": str(isolation or "").strip().lower(),
           "provider": str(provider or "").strip(), "model": str(model or "").strip(), "shell": bool(shell)}
    if project:
        out["project"] = key(str(project).strip())
        if not PROJECT_RE.fullmatch(out["project"]):
            raise Unclear("project is the repository's address, like github.com/ada/shop: a folder name isn't enough")
    if out["commit"] and not COMMIT_RE.fullmatch(out["commit"]):
        raise Unclear("commit is the full commit id (git rev-parse HEAD), not a branch or a short one")
    if out["isolation"] not in ("", "worktree"):
        raise Unclear("isolation can only be worktree")
    for k in ("provider", "model"):
        if out[k] and not WORD_RE.fullmatch(out[k]):
            raise Unclear(f"{k} is one word")
    for t in tools:
        m = TOOL_RE.fullmatch(str(t).strip())
        spec = m and m.group(2).strip()
        if not m or SPEC_RE.sub("", spec).strip():
            raise Unclear("tools are names with versions, like: node >=22 <25, python3 3.12, ffmpeg")
        out["tools"].append({"name": m.group(1), "spec": " ".join((op or "") + v for op, v in SPEC_RE.findall(spec))})
    if len(out["tools"]) > MAX_TOOLS:
        raise Unclear(f"at most {MAX_TOOLS} tools")
    if out["shell"] and (out["provider"] or out["model"]):
        raise Unclear("a command needs no provider or model")
    return out


def parse(text, key=str.lower):
    """The needs written in a task, or None when it has none. Raises Unclear."""
    blocks = BLOCK_RE.findall(text)
    if not blocks:
        if OPEN_RE.search(text):
            raise Unclear("the block has no end")
        return None
    if len(blocks) > 1:
        raise Unclear("there is more than one block")
    got = {}
    for line in blocks[0][1].splitlines():
        if not line.strip():
            continue
        name, colon, value = line.partition(":")
        name = name.strip().lower()
        if not colon or name not in FIELDS or name in got:
            raise Unclear(f"lines are \"name: value\", each once, with the names {', '.join(FIELDS)}")
        got[name] = value.strip()
    got.pop("attempt", None)
    got["tools"] = [t for t in got.get("tools", "").split(",") if t.strip()]
    return needs(**got, key=key)


def without_block(text):
    """The task without its needs: a project called like a machine doesn't tie the work to that machine."""
    return BLOCK_RE.sub("", text)


def question(n):
    """What a machine is asked. Never the task."""
    return {"v": 1, "project": n["project"], "commit": n["commit"],
            "tools": [{"name": t["name"], "version": bool(t["spec"])} for t in n["tools"]]}


def clean_question(d):
    """A question as another machine sent it, or None. Its names end up in a program call."""
    if not isinstance(d, dict) or d.get("v") != 1:
        return None
    tools = [t for t in d.get("tools") or [] if isinstance(t, dict)] if isinstance(d.get("tools"), list) else []
    project, commit, start = (str(d.get(k) or "") for k in ("project", "commit", "start"))
    if len(tools) > MAX_TOOLS or any(not TOOL_RE.fullmatch(str(t.get("name"))) or re.search(r"\s", str(t.get("name"))) for t in tools) \
            or project and not PROJECT_RE.fullmatch(project) or commit and not COMMIT_RE.fullmatch(commit) \
            or start and not START_RE.fullmatch(start):
        return None
    return {"v": 1, "project": project, "commit": commit, "start": start,
            "tools": [{"name": str(t["name"]), "version": t.get("version") is True} for t in tools]}


def question_key(name, q):
    return name + ":" + hashlib.sha256(json.dumps(q, sort_keys=True).encode()).hexdigest()[:16]


# ---------- versions ----------

def numbers(v):
    return tuple(int(x) for x in v.split("."))


def read_version(text):
    """The version in what `NAME --version` prints, or ""."""
    m = re.search(r"(?<![\w.])(?:[a-z]*[ -]?v|go)?(\d+(?:\.\d+)+)", text, re.I) or re.search(r"(?<![\w.])v?(\d+)(?![\w.])", text)
    return m.group(1) if m else ""


def version_ok(have, spec):
    """Whether version `have` meets every part of `spec`: ">=22 <25"; a bare number means that release line (3.12 takes 3.12.4)."""
    h = numbers(have)
    for op, v in SPEC_RE.findall(spec):
        w = numbers(v)
        size = max(len(h), len(w))
        a, b = h + (0,) * (size - len(h)), w + (0,) * (size - len(w))
        good = {"": h[:len(w)] == w, "=": h[:len(w)] == w, "==": a == b, ">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b}[op]
        if not good:
            return False
    return True


# ---------- one allowance, however many machines ----------

def live_windows(sub, now):
    """{kind: reset} of the readings recent enough to tell whose they are."""
    return {w.get("kind"): float(w["resets_at"]) for w in (sub or {}).get("windows") or () if isinstance(w, dict)
            and isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > now
            and now - float(w.get("read_at") or 0) < READING_MAX}


def same_allowance(a, b, now):
    """Whether two machines' sign-ins (sid, sub) draw on one allowance. By its id (a hash, sbpause.allowance) where both say it.
    Otherwise the same resets mean the same one, other resets another; without readings, the same name (sign-ins are copied under it)."""
    (sa, x), (sb, y) = a, b
    if x.get("allowance") and y.get("allowance"):
        return x["allowance"] == y["allowance"]
    if (x.get("driver") or "") != (y.get("driver") or ""):
        return False
    wa, wb = live_windows(x, now), live_windows(y, now)
    both = wa.keys() & wb.keys()
    if both:
        return all(abs(wa[k] - wb[k]) <= SAME_RESET for k in both)
    return sa == sb


def groups(subs, now):
    """[[(machine, sid)]]: the sign-ins of all machines by allowance. subs: {machine: {sid: sub}}."""
    out = []
    for n, mine in sorted(subs.items()):
        for sid, sub in sorted(mine.items()):
            for g in out:
                if any(same_allowance((sid, sub), (s, subs[m][s]), now) for m, s in g):
                    g.append((n, sid))
                    break
            else:
                out.append([(n, sid)])
    return out


def shared(subs, sent, here, now):
    """{machine: {sid: sub}} where every machine sees the whole of an allowance: the newest reading, the agents of all of them,
    and a refusal any of them got. "coming" is the weight of the last starts. sent: {sid: [{"ts", "n", "on"}]} from here."""
    import sbrouter
    out = {n: {} for n in subs}
    for g in groups(subs, now):
        all_of = [subs[n][s] for n, s in g]
        windows = {}
        for w in (w for s in all_of for w in s.get("windows") or () if isinstance(w, dict)):
            if float(w.get("read_at") or 0) >= float(windows.get(w.get("kind"), {}).get("read_at") or 0):
                windows[w.get("kind")] = w
        refusals = [s.get("refusal_state") if isinstance(s.get("refusal_state"), dict) else {} for s in all_of]
        starts = [e for sid in {s for _, s in g} for e in sent.get(sid) or () if not e.get("on") or (e["on"], sid) in g]
        coming = sbrouter.recent_starts_weight(starts, now) + sum(
            float(subs[n][s].get("recent_starts") or 0) for n, s in g if n != here)
        for n, sid in g:
            own = subs[n][sid]
            mine = own.get("refusal_state") if isinstance(own.get("refusal_state"), dict) else {}
            # a dead sign-in is that machine's copy, a used-up plan is everyone's
            state = {**mine, **{k: [e for r in refusals for e in r.get(k) or ()] for k in ("out", "short")}}
            out[n][sid] = {**own, "windows": list(windows.values()), "refusal_state": state, "coming": coming,
                           "agents": sum(float(s.get("agents") or 0) for s in all_of),
                           "burn": max(float(s.get("burn") or 0) for s in all_of), "agents_at": 0}
    return out


def pauses(found, subs, now):
    """{(machine, sid): until} with each pause on every machine that shares the allowance. found: the same, as reported."""
    out = dict(found)
    for (n, sid), until in found.items():
        mine = (subs.get(n) or {}).get(sid) or {}
        for m, other in subs.items():
            for s, sub in other.items():
                if same_allowance((sid, {**mine, "driver": sub.get("driver")} if not mine else mine), (s, sub), now):
                    out[(m, s)] = max(until, out.get((m, s), 0))
    return out


# ---------- one machine ----------

def check(what, state, why=""):
    return {"what": what, "state": state, "why": why}


def worst(rows):
    states = {r["state"] for r in rows}
    return "no" if "no" in states else "unknown" if "unknown" in states else "ok"


def tool_checks(n, report):
    out = []
    for t in n["tools"]:
        have = (report.get("tools") or {}).get(t["name"])
        have = have if isinstance(have, dict) else {}
        name, version = t["name"], str(have.get("version") or "")
        if have.get("installed") is False:
            out.append(check("tool", "no", f"{name} isn't installed"))
        elif have.get("installed") is not True:
            out.append(check("tool", "unknown", f"it didn't say if it has {name}"))
        elif not t["spec"]:
            out.append(check("tool", "ok", f"{name} is installed"))
        elif not re.fullmatch(r"\d+(\.\d+)*", version):
            out.append(check("tool", "unknown", f"{name} is installed, but its version can't be read"))
        else:
            good = version_ok(version, t["spec"])
            out.append(check("tool", "ok" if good else "no", f"{name} {version}" + ("" if good else f" is installed, the task needs {t['spec']}")))
    return out


def project_checks(n, m, report):
    """m: "project" (T3's id of it there), "cant" (why no copy could be made), "fetch" (where the commit can come from),
    "origin" ("unknown" when this machine doesn't know the commit either)."""
    if not n["project"]:
        return []
    if not m.get("project"):
        return [check("project", "no", "it couldn't get a copy of the project") if m.get("cant") else
                check("project", "unknown", "it doesn't have the project yet and can get a copy for a later start")]
    out = [check("project", "ok", "it has the project")]
    if n["commit"]:
        if report.get("commit") is True:
            out.append(check("commit", "ok", "it has the commit"))
        elif m.get("fetch"):
            out.append(check("commit", "ok", f"it can fetch the commit from {m['fetch']}"))
        elif report.get("commit") is False and m.get("origin") == "unknown":
            out.append(check("commit", "unknown", "it doesn't have the commit, and nothing here says if the project's origin does"))
        elif report.get("commit") is False:
            out.append(check("commit", "no", "it doesn't have the commit and has nowhere to fetch it from"))
        else:
            out.append(check("commit", "unknown", "it didn't say if it has the commit"))
    return out


def provider_checks(sid, model, m, report, now, provider_max):
    """(checks, whether the plan is nearly used up) of one sign-in."""
    import sbrouter
    ready = report.get("ready") if isinstance(report.get("ready"), dict) else {}
    driver = ready.get(sid) or m.get("driver") or ""
    out = []
    name = PROGRAMS.get(driver, ("", "its agent"))[1]
    installed = (report.get("agents") or {}).get(driver)
    if installed is not None:
        out.append(check("program", "ok" if installed is True else "no", f"{name} is installed" if installed is True else f"{name} isn't installed"))
    if sid not in ready:
        return out + [check("sign-in", "no", f"no saved sign-in for {name}")], False
    out.append(check("sign-in", "ok", "a sign-in is saved"))
    if m.get("paid", {}).get(sid):
        out.append(check("billing", "no", m["paid"][sid]))
    if not sbrouter.serves(driver, model):
        return out + [check("provider", "no", "the model needs another provider")], False
    if sid in m.get("refused_models", ()):
        out.append(check("provider", "no", "the model was refused there in the last minutes"))
    seen = (report.get("providers") or {}).get(sid)
    seen = seen if isinstance(seen, dict) else {}
    at = seen.get("at")
    if type(at) not in (int, float) or not at or not -60 <= now - at < provider_max:
        out.append(check("provider", "unknown", "the provider hasn't confirmed the sign-in lately"))
    elif seen.get("ok") is not True:
        out.append(check("provider", "no", "the sign-in is saved, but the provider didn't accept it"))
    elif model and model not in (seen.get("models") if isinstance(seen.get("models"), list) else ()):
        out.append(check("provider", "unknown", "nothing there says the model is offered"))
    else:
        out.append(check("provider", "ok", "the provider confirmed it lately"))
    until = m.get("paused", {}).get(sid) or 0
    if until > now:
        out.append(check("allowance", "no", f"the plan is used up, look again in {sbrouter.fmt_hours((until - now) / 3600)}"))
        return out, False
    sub, low = (m.get("subs") or {}).get(sid), False
    if sub:
        ev = sbrouter.evaluate(sub, now, model, recent_starts=sub.get("coming") or 0, allow_api_billing=True, allow_unverified_billing=True)
        if ev["state"] not in ("ok", "unknown"):
            out.append(check("allowance", "no", "the plan is used up or refuses the model"))
        low = ev["state"] == "ok" and not ev["fits"]
    return out, low


def judge(n, m, now, provider_max=6 * 3600):
    """One machine: {"name", "state", "checks", "sub", "low", "room"}. m, gathered by sbplace: "name", "room", "stop" (why it takes
    no work at all), "report" (its answer, None without a recent one), "sids" (the sign-ins the task may use, the wanted one
    first) and what the functions above read."""
    out = {"name": m["name"], "room": m.get("room"), "sub": "", "low": False}
    if m.get("stop"):
        return {**out, "state": "no", "checks": [check("machine", "no", m["stop"])]}
    report = m.get("report")
    if not isinstance(report, dict):
        return {**out, "state": "unknown", "checks": [check("machine", "unknown", "it didn't say what it has")]}
    rows = project_checks(n, m, report) + tool_checks(n, report) + list(m.get("extra") or ())
    if not n["shell"] and m.get("sids"):
        tries = [(sid, *provider_checks(sid, m.get("model") or "", m, report, now, provider_max)) for sid in m["sids"]]
        order = {"ok": 0, "unknown": 1, "no": 2}
        sid, got, low = min(tries, key=lambda t: (order[worst(t[1])], t[2]))      # the wanted one wins a tie
        good = [t[0] for t in tries if worst(t[1]) == "ok" and t[2] == low]
        if len(good) > 1:
            import sbrouter
            subs = [m["subs"][s] for s in good if s in (m.get("subs") or {})]
            best = sbrouter.choose(subs, now, m.get("model") or "", starts_by_sub={s["id"]: s.get("coming") or 0 for s in subs if s.get("id")})
            sid = best["id"] if best and best["id"] in good else sid
        rows += got
        out.update(sub=sid, low=low)
    return {**out, "state": worst(rows), "checks": rows}


def why_not(row):
    """The reasons that count, for a log or a sentence: "no ffmpeg; ..."."""
    return "; ".join(c["why"] for c in row["checks"] if c["state"] == row["state"])


# ---------- all machines ----------

def usable(rows, here):
    """The machines the task may start on. This one also when something isn't known: it is where the task starts without
    treehouse. Those whose plan is nearly used up only when no other is left."""
    ok = {n: r for n, r in rows.items() if r["state"] == "ok" or n == here and r["state"] == "unknown"}
    return {n for n, r in ok.items() if not r["low"]} or set(ok)


def explain(n, rows, here, to, why):
    """`box balance --explain --json`. Only what concerns this task: nothing about who else works on a machine."""
    count = {w: sum(1 for r in rows.values() if WORDS[r["state"]] == w) for w in WORDS.values()}
    return {"here": here, "needs": n, "to": to, "why": why, "summary": count, "machines": [
        {"name": r["name"], "state": WORDS[r["state"]], "room": r["room"], "why": why_not(r) if r["state"] != "ok" else "",
         "checks": r["checks"]} for r in rows.values()]}


def summary_text(count):
    """One line for a small space."""
    return f"{count['eligible']} can run it, {count['refused']} can't, {count['unknown']} not known"


def explain_text(d):
    n = d["needs"]
    asked = [n["project"], n["commit"] and "commit " + n["commit"][:12], *((t["name"] + " " + t["spec"]).strip() for t in n["tools"]),
             n["provider"], n["model"], "no AI sign-in" if n["shell"] else ""]
    lines = ["The task needs: " + (", ".join(x for x in asked if x) or "nothing in particular")]
    for m in d["machines"]:
        lines.append(f"  {m['name'] + (' (here)' if m['name'] == d['here'] else ''):<22} " + (
            f"can run it, room {m['room'] or 0:g}" if m["state"] == "eligible" else
            ("can't run it: " if m["state"] == "refused" else "not known: ") + m["why"]))
    lines.append(summary_text(d["summary"]) + ".")
    lines.append(f"It would start on {d['to']}: {d['why']}." if d["to"] else f"It would start nowhere: {d['why']}.")
    return "\n".join(lines)


def nowhere_text(rows, here):
    """What the calling agent is told once when no machine can run its task."""
    said = "\n".join(f"- {r['name']}{' (here)' if r['name'] == here else ''}: {'not known: ' if r['state'] == 'unknown' else ''}{why_not(r)}"
                     for r in rows.values())
    return (f"treehouse: no machine is known to have what this task needs.\n{said}\nPut in place what is missing, or change the "
            "treehouse-needs block, and make the call again. Made again exactly as it was, it starts here all the same.")


# ---------- one start, once ----------

START_RE = re.compile(r"th-[0-9a-f]{16}")
CLEAR_RE = re.compile(r"\b(?:not[ _]found|invalid|unsupported|forbidden|unauthori[sz]ed|denied|rejected|unavailable|disabled|"
                      r"does(?:n't| not) exist|no such|unknown (?:project|model|provider|environment)|link it again)\b", re.I)
UNCLEAR_RE = re.compile(r"time[d]?[ -]?out|abort|interrupt|disconnect|connection|network|socket|econn|no (?:response|answer|reply)|"
                        r"(?:did not|didn't) (?:respond|answer|reply)|cancel|\blost\b|may have|\b5\d\d\b|reachable", re.I)


def start_id(*parts):
    return "th-" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def start_note(sid):
    return f"\n\n(treehouse start id: {sid})"


def failure(text):
    """What T3's error for a start says about it: "model", "refused" (it certainly didn't start) or "unclear". Anything not
    recognised is unclear: then the machine is asked before another start."""
    if re.search(r"\bmodel_unavailable\b", text, re.I):
        return "model"
    return "refused" if CLEAR_RE.search(text) and not UNCLEAR_RE.search(text) else "unclear"
