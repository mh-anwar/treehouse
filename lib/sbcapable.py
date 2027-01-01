"""What a portable task needs, and which machines have it. Pure: facts in, reasons out (lib/sbplace.py does the asking).

An agent writes what its task needs into the task text, because T3's tools have no field for it:

    ```treehouse-needs
    project: github.com/ada/shop
    commit: 0123456789abcdef0123456789abcdef01234567
    tools: node >=22 <25, ffmpeg
    isolation: worktree
    transfer: large
    provider: codex
    model: some-model
    ```

Every line is optional. `box balance --explain` takes the same as options. `attempt: 2` says that a second start with the same
task is wanted, and isn't a repeat of the first (lib/sbstarts.py).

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
import math
import re

FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
NAME = "treehouse-needs"
FIELDS = ("project", "commit", "tools", "isolation", "provider", "model", "attempt", "transfer")
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9.-]*(?::\d+)?(?:/[\w.~-]+)+", re.I)
COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TOOL_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.+-]{0,40})(?:\s+(.*)|((?:[<>=]).*))?")
PROGRAM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,40}")     # a plain name, never a path
ID_RE = re.compile(r"[\w.:@-]{1,200}")
DEST_RE = re.compile(r"(?!-)[A-Za-z0-9._@-]{1,100}")            # user@machine, as sbmulti.ssh_dest takes it
HASH_RE = re.compile("[0-9a-f]{16}")                            # sbpause.allowance
VERSION_RE = re.compile(r"\d{1,9}(?:\.\d{1,9}){0,5}")
SPEC_RE = re.compile(r"(>=|<=|==|=|>|<)?\s*v?(\d+(?:\.\d+)*)")
START_RE = re.compile(r"th-[0-9a-f]{16}")       # lib/sbstarts.py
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

def needs(project="", commit="", tools=(), isolation="", provider="", model="", shell=False, key=str.lower, transfer=""):
    """The checked needs. key: how a repository address becomes the project's identity (sbplace.repo_key)."""
    out = {"project": "", "commit": str(commit or "").strip().lower(), "tools": [], "isolation": str(isolation or "").strip().lower(),
           "provider": str(provider or "").strip(), "model": str(model or "").strip(), "shell": bool(shell)}
    if transfer not in ("", "large"):
        raise Unclear("transfer can only be large")
    if transfer:
        out["transfer"] = transfer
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
        spec = m and (m.group(2) or m.group(3) or "").strip()
        if not m or SPEC_RE.sub("", spec).strip():
            raise Unclear("tools are names with versions, like: node >=22 <25, python3 3.12, ffmpeg")
        out["tools"].append({"name": m.group(1), "spec": " ".join((op or "") + v for op, v in SPEC_RE.findall(spec))})
    if len(out["tools"]) > MAX_TOOLS:
        raise Unclear(f"at most {MAX_TOOLS} tools")
    if out["shell"] and (out["provider"] or out["model"]):
        raise Unclear("a command needs no provider or model")
    return out


def blocks(text):
    """([(start, end, lines)], whether one has no end) of the needs blocks in a Markdown text. Only fences that stand alone: one inside
    another fence, or indented as code, is an example."""
    out, fence, start, body, at = [], None, 0, None, 0
    for raw in text.split("\n"):
        line, begin = raw.rstrip("\r"), at
        at += len(raw) + 1
        m = FENCE_RE.fullmatch(line)
        mark, info = (m.group(1), m.group(2).strip()) if m else ("", "")
        if fence:
            if mark and mark[0] == fence[0] and len(mark) >= len(fence) and not info:
                if body is not None:
                    out.append((start, min(at, len(text)), body))
                fence, body = None, None
            elif body is not None:
                body.append(line)
        elif mark and not (mark[0] == "`" and "`" in info):
            fence, start, body = mark, begin, [] if info.split()[:1] == [NAME] else None
    return out, body is not None


def parse(text, key=str.lower):
    """The needs written in a task, or None when it has none. Raises Unclear."""
    if NAME not in text:
        return None
    found, unfinished = blocks(text)
    if unfinished:
        raise Unclear("the block has no end")
    if not found:
        return None
    if len(found) > 1:
        raise Unclear("there is more than one block")
    got = {}
    for line in found[0][2]:
        if not line.strip():
            continue
        name, colon, value = line.partition(":")
        name = name.strip().lower()
        if not colon or name not in FIELDS or name in got:
            raise Unclear(f"lines are \"name: value\", each once, with the names {', '.join(FIELDS)}")
        got[name] = value.strip()
    attempt = got.pop("attempt", "1")
    if not re.fullmatch(r"[1-9]\d{0,3}", attempt):
        raise Unclear("attempt is a number")
    got["tools"] = [t for t in got.get("tools", "").split(",") if t.strip()]
    return {**needs(**got, key=key), "attempt": int(attempt)}


def without_block(text):
    """The task without its needs: a project called like a machine doesn't tie the work to that machine."""
    for a, b, _ in reversed(blocks(text)[0] if NAME in text else ()):
        text = text[:a] + text[b:]
    return text


def question(n, agent="", sign_in="", model="", scratch=False):
    """What a machine is asked: only what decides about this task, and never the task."""
    return {"v": 1, "project": n["project"], "commit": n["commit"], "scratch": bool(scratch),
            "tools": [{"name": t["name"], "version": bool(t["spec"])} for t in n["tools"]],
            "agent": "" if n["shell"] else agent, "sign_in": "" if n["shell"] else sign_in, "model": "" if n["shell"] else model}


def clean_question(d):
    """A question as another machine sent it, or None. Its names end up in a program call."""
    if not isinstance(d, dict) or type(d.get("v")) is not int or d["v"] != 1 or not isinstance(d.get("tools", []), list) \
            or any(not isinstance(d.get(k, ""), str) for k in ("project", "commit", "start", "agent", "sign_in", "model")):
        return None
    tools = d.get("tools", [])
    if len(tools) > MAX_TOOLS or any(not isinstance(t, dict) or not isinstance(t.get("name"), str) or not PROGRAM_RE.fullmatch(t["name"])
                                     for t in tools):
        return None
    out = {k: d.get(k, "") for k in ("project", "commit", "start", "agent", "sign_in", "model")}
    shape = {"project": PROJECT_RE, "commit": COMMIT_RE, "start": START_RE, "sign_in": ID_RE, "model": WORD_RE}
    if any(out[k] and not r.fullmatch(out[k]) for k, r in shape.items()) or out["agent"] and out["agent"] not in PROGRAMS:
        return None
    return {**out, "v": 1, "scratch": d.get("scratch") is True,
            "tools": [{"name": t["name"], "version": t.get("version") is True} for t in tools]}


def number(v, low=0.0, high=1e12):
    """v when it is a real number in that range, else None."""
    return v if type(v) in (int, float) and math.isfinite(v) and low <= v <= high else None


def word(v, shape=ID_RE):
    return v if isinstance(v, str) and shape.fullmatch(v) else ""


def clean_sign_in(d, now):
    """One sign-in of another machine, or None. Every part that isn't right counts as not said."""
    if not isinstance(d, dict) or not isinstance(d.get("driver"), str) or d["driver"] not in PROGRAMS:
        return None
    out = {"driver": d["driver"], "billing": d["billing"] if d.get("billing") in ("subscription", "proxy", "api_key") else "unknown",
           "never": d.get("never") is not False, "allowance": word(d.get("allowance"), HASH_RE),
           "worked": number(d.get("worked"), 0, now + 60) or 0, "seen": None, "paused": None, "plan": None}
    seen = d.get("seen")
    if isinstance(seen, dict) and number(seen.get("at"), 1, now + 60) and type(seen.get("ok")) is bool:
        out["seen"] = {"at": seen["at"], "ok": seen["ok"], "offers": seen["offers"] if type(seen.get("offers")) is bool else None}
    p = d.get("paused")
    if isinstance(p, dict) and number(p.get("until"), 1, now + 400 * 86400) and number(p.get("at"), 0, now + 60) is not None:
        out["paused"] = {"until": p["until"], "at": p["at"], "all": p.get("all") is not False}      # for every model, unless it says otherwise
    plan = d.get("plan")
    if isinstance(plan, dict) and isinstance(plan.get("windows"), list) and len(plan["windows"]) <= 8:
        wins = [{k: w.get(k) for k in ("kind", "left", "resets_at", "read_at", "size") if w.get(k) is not None} for w in plan["windows"] if isinstance(w, dict)]
        wins = [w for w in wins if w.get("kind") in ("5h", "day", "week", "month") and number(w.get("left"), 0, 1) is not None
                and all(number(w[k]) is not None for k in ("resets_at", "read_at", "size") if k in w)]
        units, agents, burn, recent = (number(plan.get(k), 0, 1e6) for k in ("plan_units", "agents", "burn", "recent_starts"))
        out["plan"] = {"windows": wins, "plan_units": units or 1.0, "agents": agents or 0, "burn": burn or 0.0, "recent_starts": recent or 0.0,
                       "preference": plan["preference"] if plan.get("preference") in ("normal", "prefer", "reserve") else "normal",
                       "refused": plan["refused"] if plan.get("refused") in ("", "out", "short", "dead", "disabled") else "dead",
                       "until": number(plan.get("until")) or 0}
    return out


def clean_answer(d, q, now):
    """What another machine said about question q, rebuilt from the parts that have the right form; None when it is no answer. A part
    that isn't right is missing, which is judged as not known."""
    if not isinstance(d, dict) or type(d.get("v")) is not int or d["v"] != 1:
        return None
    tools, programs, signs = (d.get(k) if isinstance(d.get(k), dict) else {} for k in ("tools", "programs", "sign_ins"))
    out = {"v": 1, "env": word(d.get("env")), "project": word(d.get("project")) if q["project"] else "",
           "scratch": word(d.get("scratch")) if q.get("scratch") else "", "commit": d["commit"] if type(d.get("commit")) is bool else None,
           "recipe": word(d.get("recipe")), "tools": {}, "programs": {k: v for k, v in programs.items() if k in PROGRAMS and type(v) is bool},
           "sign_ins": {}}
    for t in q["tools"]:
        have = tools.get(t["name"])
        if isinstance(have, dict) and type(have.get("installed")) is bool:
            out["tools"][t["name"]] = {"installed": have["installed"], "version": word(have.get("version"), VERSION_RE)}
    for sid, x in list(signs.items())[:50]:
        x = clean_sign_in(x, now) if word(sid) else None
        if x and (x["driver"] == q["agent"] or sid == q["sign_in"]):
            out["sign_ins"][sid] = x
    return out


def clean_info(d):
    """A machine's _route-info with the parts of the wrong kind taken out, before it is kept."""
    out = dict(d)
    for k in ("projects", "clones", "ready", "billing", "workspaces"):
        kind = dict if k == "workspaces" else str
        if k in out:
            out[k] = {a: b for a, b in out[k].items() if isinstance(b, kind)} if isinstance(out[k], dict) else {}
    for k in ("router", "providers"):
        if k in out:
            out[k] = {a: b for a, b in out[k].items() if isinstance(b, dict)} if isinstance(out[k], dict) else {}
    if "envs" in out:
        out["envs"] = [x for x in out["envs"] if isinstance(x, str)] if isinstance(out["envs"], list) else []
    for k in ("env", "scratch"):
        if k in out and not isinstance(out[k], str):
            out[k] = ""
    if "back" in out:
        out["back"] = word(out["back"], DEST_RE)
    return out


def question_key(name, q):
    return name + ":" + hashlib.sha256(json.dumps(q, sort_keys=True).encode()).hexdigest()[:16]


# ---------- versions ----------

def numbers(v):
    return tuple(int(x) for x in v.split("."))


def read_version(name, text):
    """The version in what `NAME --version` printed, or "". Only where versions stand: after "version", or as the number of the first
    lines, before any copyright. A lone number only right after the name."""
    for line in [x for x in text.splitlines() if x.strip()][:3]:
        line = re.split(r"copyright|\(c\)", line, maxsplit=1, flags=re.I)[0].strip()
        m = re.search(r"\bversion:?\s+\"?(?:go|[vnr])?(\d+(?:\.\d+){1,5})", line, re.I) \
            or re.search(r"(?:^|[\s(\"]|[A-Za-z]-)(?:go|[vnr])?(\d+(?:\.\d+){1,5})(?![\w:/])", line) \
            or re.fullmatch(rf"v?(\d+)|{re.escape(name)}(?: version)?[ -]v?(\d+)(?: .*)?", line, re.I)
        if m:
            return word(next(x for x in m.groups() if x), VERSION_RE)
    return ""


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
    return {w["kind"]: w["resets_at"] for w in (sub.get("plan") or {}).get("windows") or ()
            if w.get("resets_at", 0) > now and now - w.get("read_at", 0) < READING_MAX}


def same_sign_in(local, remote):
    """Only affirmative account evidence for Auto. A proxy URL or coincident resets cannot identify a person."""
    return bool(local and remote and local["driver"] == remote["driver"] and
                local["billing"] == remote["billing"] == "subscription" and
                local["allowance"] and local["allowance"] == remote["allowance"])


def same_allowance(a, b, now):
    """Whether two sign-ins (name, clean_sign_in) draw on one allowance: "yes" by their ids, "maybe" by a guess, "" for no. The guess:
    the same resets, else the same name (sign-ins are copied under it). Always asked about two, never passed on: what may be the same
    as two known allowances doesn't make those two one."""
    (sa, x), (sb, y) = a, b
    if x["allowance"] and y["allowance"]:
        return "yes" if x["allowance"] == y["allowance"] else ""
    if x["driver"] != y["driver"]:
        return ""
    wa, wb = live_windows(x, now), live_windows(y, now)
    both = wa.keys() & wb.keys()
    return "maybe" if (all(abs(wa[k] - wb[k]) <= SAME_RESET for k in both) if both else sa == sb) else ""


def only_paused(driver, allowance, until, at):
    """A sign-in of which only a pause is known."""
    return {"driver": driver, "billing": "unknown", "never": False, "allowance": allowance, "worked": 0, "seen": None, "plan": None,
            "paused": {"until": until, "at": at}}


def observations(answers, model, key):
    """What the machines' answers say about used-up allowances, for newest(): that there is room is an observation too. An answer is about one
    model; it also says whether the sign-in is used up for every model ("")."""
    out = []
    for n, a in answers.items():
        for sid, x in a["sign_ins"].items():
            p, plan, said = x["paused"], x["plan"] or {}, {"": (0, 0), model: (0, 0)}
            if p:
                said["" if p["all"] else model] = (p["until"], p["at"])
            if plan.get("refused") in ("out", "short"):
                said[model] = max(said[model], (plan["until"], a["ts"]))
            out += [{"machine": n, "key": key(sid), "sid": sid, "driver": x["driver"], "allowance": x["allowance"], "model": m, "until": until, "at": at,
                     "seen": a["ts"]} for m, (until, at) in said.items()]
    return out


def newest(kept, new, now):
    """One observation per machine, sign-in and scope: the last one made, whenever it is read. {"machine", "key" (the sign-in), "sid" (its name, "" when
    not known), "driver", "allowance", "model" ("" for every one), "until" (0: there is room), "at", "seen" (when it was made)}."""
    best = {}
    for e in [*(kept if isinstance(kept, list) else ()), *new]:
        if not isinstance(e, dict) or any(not isinstance(e.get(k), str) for k in ("machine", "key", "sid", "driver", "allowance", "model")) or any(
                number(e.get(k)) is None for k in ("until", "at", "seen")) or now - e["seen"] > 86400 and e["until"] <= now:
            continue
        k = e["machine"], e["key"], e["model"]
        old = best.get(k)
        if not old or (e["seen"], e["until"]) > (old["seen"], old["until"]):
            best[k] = {**e, **{f: e[f] or (old or e)[f] for f in ("sid", "driver", "allowance")}}
    return sorted(best.values(), key=lambda e: e["seen"])[-500:]


def with_pauses(answers, heard, model, now, key):
    """{machine: {sid: clean_sign_in}} of the answers, with the pauses that hold by the newest observations, silent machines' included."""
    held = {}
    for e in heard:
        k = e["machine"], e["key"]
        if e["until"] > now and e["model"] in ("", model) and e["until"] > held.get(k, {"until": 0})["until"]:
            held[k] = e
    out = {}
    for n, a in answers.items():
        out[n] = {}
        for sid, x in a["sign_ins"].items():
            e, plan = held.pop((n, key(sid)), None), x["plan"]
            if plan and plan["refused"] in ("out", "short"):      # it is among the observations
                plan = {**plan, "refused": ""}
            out[n][sid] = {**x, "plan": plan, "paused": {"until": e["until"], "at": e["at"]} if e else None}
    for (n, k), e in held.items():
        out.setdefault(n, {})[e["sid"] or k] = only_paused(e["driver"], e["allowance"], e["until"], e["at"])
    return out


def shared(signs, sent, here, now):
    """{(machine, sid): sbrouter's sub, with "paused": until} where each sees the whole of its allowance: the newest reading, the agents
    and starts of all machines, a refusal or pause any of them got. signs: {machine: {sid: clean_sign_in}}. sent: this machine's
    last starts, {sid: [{"ts", "n", "on"}]}. A pause ends early only by proof: the same sign-in or the same id worked since."""
    import sbrouter
    all_of, out = [(n, sid, x) for n, mine in sorted(signs.items()) for sid, x in sorted(mine.items())], {}
    for n, sid, x in all_of:
        near = [(m, s, y, "yes" if (m, s) == (n, sid) else same_allowance((sid, x), (s, y), now)) for m, s, y in all_of]
        near = [t for t in near if t[3]]
        plans = [y["plan"] for _, _, y, _ in near if y["plan"]]
        windows, sure = {}, len({y["allowance"] for _, _, y, _ in near if y["allowance"]}) < 2
        for w in (w for p in plans for w in p["windows"]):
            old = windows.get(w["kind"])
            if not old or (w.get("read_at", 0) > old.get("read_at", 0) if sure else w["left"] < old["left"]):
                windows[w["kind"]] = w
        worked = max(y["worked"] for _, _, y, how in near if how == "yes")
        stops = [y["paused"] for _, _, y, _ in near if y["paused"] and y["paused"]["until"] > now and y["paused"]["at"] >= worked]
        starts = [e for s, rows in sent.items() for e in rows if isinstance(e, dict) and any(
            s == t[1] and e.get("on") in (None, "", t[0]) for t in near)]
        own = x["plan"] or {}
        out[(n, sid)] = {
            "id": sid, "driver": x["driver"], "billing": x["billing"], "preference": "never" if x["never"] else own.get("preference", "normal"),
            "plan_units": own.get("plan_units", 1.0), "windows": list(windows.values()), "agents_at": 0,
            "agents": sum(p["agents"] for p in plans), "burn": max((p["burn"] for p in plans), default=0.0),
            "refusal_state": {"out": [{"scope": "account", "until": p["until"]} for p in plans if p["refused"] in ("out", "short")]},
            "dead": own.get("refused") in ("dead", "disabled"),       # that machine's copy, not everyone's plan
            "paused": max((p["until"] for p in stops), default=0),
            "coming": sbrouter.recent_starts_weight(starts, now) + sum(y["plan"]["recent_starts"] for m, _, y, _ in near if m != here and y["plan"])}
    return out


# ---------- one machine ----------

def check(what, state, why=""):
    return {"what": what, "state": state, "why": why}


def worst(rows):
    states = {r["state"] for r in rows}
    return "no" if "no" in states else "unknown" if "unknown" in states else "ok"


def tool_checks(n, answer):
    out = []
    for t in n["tools"]:
        have, name = answer["tools"].get(t["name"]) or {}, t["name"]
        version = have.get("version") or ""
        if have.get("installed") is False:
            out.append(check("tool", "no", f"{name} isn't installed"))
        elif not have:
            out.append(check("tool", "unknown", f"it didn't say if it has {name}"))
        elif not t["spec"]:
            out.append(check("tool", "ok", f"{name} is installed"))
        elif not version:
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


def provider_checks(sid, m, now, provider_max):
    """(checks, whether the plan is nearly used up) of one sign-in."""
    import sbrouter
    x, model = m["answer"]["sign_ins"].get(sid), m.get("model") or ""
    driver = x["driver"] if x else m.get("driver") or ""
    name = PROGRAMS.get(driver, ("", "its agent"))[1]
    has = m["answer"]["programs"].get(driver)
    out = [check("program", "ok", f"{name} is installed") if has else check("program", "no", f"{name} isn't installed") if has is False else
           check("program", "unknown", f"it didn't say if {name} is installed")]
    if not x:
        return out + [check("sign-in", "no", f"no saved sign-in for {name}")], False
    out.append(check("sign-in", "ok", "a sign-in is saved"))
    if x["never"] and not (m.get("chosen") and sid == m["sids"][0]):
        out.append(check("choice", "no", "that plan is set to get no new work by itself"))
    if m.get("paid", {}).get(sid):
        out.append(check("billing", "no", m["paid"][sid]))
    if not sbrouter.serves(driver, model):
        return out + [check("provider", "no", "the model needs another provider")], False
    if sid in m.get("refused_models", ()):
        out.append(check("provider", "no", "the model was refused there in the last minutes"))
    seen = x["seen"]
    if not seen or not -60 <= now - seen["at"] < provider_max:
        out.append(check("provider", "unknown", "the provider hasn't confirmed the sign-in lately"))
    elif not seen["ok"]:
        out.append(check("provider", "no", "the sign-in is saved, but the provider didn't accept it"))
    elif model and not seen["offers"]:
        out.append(check("provider", "unknown", "nothing there says the model is offered"))
    else:
        out.append(check("provider", "ok", "the provider confirmed it lately"))
    sub = m["subs"][sid]
    if sub["paused"] > now:
        return out + [check("allowance", "no", f"the plan is used up, look again in {sbrouter.fmt_hours((sub['paused'] - now) / 3600)}")], False
    ev = sbrouter.evaluate({**sub, "preference": "normal"}, now, model, recent_starts=sub["coming"], allow_api_billing=True, allow_unverified_billing=True)
    if sub["dead"] or ev["state"] not in ("ok", "unknown"):
        out.append(check("allowance", "no", "the plan is used up or refuses the model"))
    return out, ev["state"] == "ok" and not ev["fits"]


def judge(n, m, now, provider_max=6 * 3600):
    """One machine: {"name", "state", "checks", "sub", "low", "room"}. m, gathered by sbplace: "name", "room", "stop" (why it takes
    no work at all), "answer" (clean_answer, None without a recent one), "sids" (the sign-ins the task may use, the wanted one
    first) and what the functions above read."""
    out = {"name": m["name"], "room": m.get("room"), "sub": "", "low": False}
    if m.get("stop"):
        return {**out, "state": "no", "checks": [check("machine", "no", m["stop"])]}
    if not m.get("answer"):
        return {**out, "state": "unknown", "checks": [check("machine", "unknown", "it didn't say what it has")]}
    rows = project_checks(n, m, m["answer"]) + tool_checks(n, m["answer"]) + list(m.get("extra") or ())
    if not n["shell"] and m.get("sids"):
        import sbrouter
        tries = [(sid, *provider_checks(sid, m, now, provider_max)) for sid in m["sids"]]
        order = {"ok": 0, "unknown": 1, "no": 2}
        sid, got, low = min(tries, key=lambda t: (order[worst(t[1])], t[2]))      # the wanted one wins a tie
        good = {t[0]: t[1] for t in tries if worst(t[1]) == "ok" and t[2] == low}
        if len(good) > 1:
            subs = [m["subs"][s] for s in good]
            best = sbrouter.choose(subs, now, m.get("model") or "", starts_by_sub={x["id"]: x["coming"] for x in subs})
            sid = best["id"] if best else sid
            got = good.get(sid, got)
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
             n["provider"], n["model"], "large transfer" if n.get("transfer") else "", "no AI sign-in" if n["shell"] else ""]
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
