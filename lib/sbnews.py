"""What an update brought, and the few things it can't do by itself (`box news`, the dashboard's Update card).

Two folders ship with every release:

share/whatsnew/X.Y.Z.md      what changed, in plain words: "## Heading" lines and "- " items, nothing else. Also the text of
                             the GitHub release. A release that has none only brought newer packages.
share/update-steps/NAME.toml a step an update needs from somebody, for the rare change that no program can make
                             (CONTRIBUTING.md, "When an update needs a step"). Every machine evaluates every step at its
                             hourly check: the checks look at the machine, never at a version, so a machine that skipped
                             versions, joined a group later or was set up from an old copy gets the same answer.

A step is open from the moment all its `when` checks hold until all its `done` checks do. Nothing else closes it: not an
agent that says it is done, and not a `when` that stops holding halfway through the work. Once done it stays done, so
a person who later chooses otherwise isn't asked again. An open step is a problem like any other (lib/sbproblems.py): one
for all machines, handed to one agent, which asks a person only when the step says that a person must act.

Stdlib only; reads the machine, changes nothing but its own state file."""

import os
import re
import subprocess
import time
import tomllib

import sbcommon as sb

STEPS = os.path.join(sb.STATE_DIR, "update-steps.json")   # root's, readable by all: {"steps": {name: {state, since, done?, error?}}}
OPTIONS = "/etc/treehouse/options.json"                   # nix/parts/core.nix: {option: {"set": bool, "value"?: ...}}
COMMAND_S = 60
VERSION_RE = re.compile(r"(?:nixos-)?v?(\d+)\.(\d+)\.(\d+)(?:-nightly\.\d{8}\.\d+)?")
NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


# ---------- what changed ----------

def version_key(name):
    """(3, 1, 0) for "nixos-v3.1.0", "3.1.0" and its nightlies; None for anything else."""
    m = VERSION_RE.fullmatch(str(name or ""))
    return tuple(map(int, m.groups())) if m else None


def shown(name):
    """A release's name as people read it: "3.1.0"."""
    return re.sub(r"^(nixos-)?v(?=\d)", "", str(name or ""))


def installed(update):
    """The name of the release this machine runs ("3.1.0"), or "" when it runs something that isn't one (deployed by hand
    since). update: update.json."""
    import sbdistro
    import sbrecovery
    full = str(update.get("commit_full") or update.get("commit") or "")
    runs = sbdistro.nixos_commit(sbdistro.NIXOS_RUNNING)
    return shown(update.get("version")) if not runs or sbrecovery.same_commit(runs, full) else ""


def parse_changes(text):
    """[(heading, [item, ...])] of a whatsnew file."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## "):
            out.append((s[3:].strip(), []))
        elif s.startswith("- "):
            if not out:
                out.append(("", []))
            out[-1][1].append(s[2:].strip())
        elif s and not s.startswith("#") and line[:1].isspace() and out and out[-1][1]:
            out[-1][1][-1] += " " + s
    return [(h, items) for h, items in out if items]


def changes(version="", previous="", folder=None):
    """[(release, [(heading, items)])], newest first: what a machine got that went from `previous` to `version`, every
    release in between included. The newest one that `version` has when that is none, or `previous` isn't known."""
    folder = folder or os.path.join(sb.SHARE_DIR, "whatsnew")
    try:
        names = [n[:-3] for n in os.listdir(folder) if n.endswith(".md") and version_key(n[:-3])]
    except OSError:
        return []
    top, low = version_key(version), version_key(previous)
    names = sorted((n for n in names if not top or version_key(n) <= top), key=version_key, reverse=True)
    pick = [n for n in names if low and version_key(n) > low] or names[:1]
    out = []
    for n in pick:
        try:
            with open(os.path.join(folder, n + ".md"), encoding="utf-8") as f:
                out.append((n, parse_changes(f.read())))
        except OSError:
            continue
    return out


# ---------- steps: the files ----------

FIELDS = {"since": str, "title": str, "why": str, "when": list, "do": str, "restarts": str, "done": list, "by": str}


def step_problems(name, d):
    """What is wrong with a step's file ([] when nothing is); the tests hold every shipped one to it."""
    bad = [f"{k} is missing" for k, t in FIELDS.items() if not isinstance(d.get(k), t) or not d.get(k)]
    bad += [f"{k} isn't a field" for k in d if k not in FIELDS and k != "ask"]
    if not NAME_RE.fullmatch(name):
        bad.append("the file's name is lowercase words with dashes")
    if not version_key(d.get("since")):
        bad.append("since is a release, like 3.1.0")
    if d.get("by") not in ("agent", "person"):
        bad.append('by is "agent" or "person"')
    if (d.get("by") == "person") != bool(d.get("ask")):
        bad.append("ask is the question for the person, and only by = \"person\" has one")
    for c in [*(d.get("when") or []), *(d.get("done") or [])]:
        if not isinstance(c, dict) or c.get("check") not in CHECKS:
            bad.append(f"no such check: {c.get('check') if isinstance(c, dict) else c}")
            continue
        need, may = CHECKS[c["check"]][1:]
        keys = set(c) - {"check", "not"}
        if not need <= keys or keys - need - may:
            bad.append(f"{c['check']} takes {', '.join(sorted(need | may)) or 'nothing'}")
    return bad


def steps(folder=None):
    """{name: step} of the installed release. One that isn't in order is left out, so a typo in one never stops the
    others; the tests refuse it before it ships."""
    folder = folder or os.path.join(sb.SHARE_DIR, "update-steps")
    out = {}
    try:
        names = sorted(n[:-5] for n in os.listdir(folder) if n.endswith(".toml"))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(folder, n + ".toml"), "rb") as f:
                d = tomllib.load(f)
        except (OSError, ValueError):
            continue
        if not step_problems(n, d):
            out[n] = d
    return out


def key_of(name):
    """The step's problem: the same on every machine, so one agent does them all."""
    import sbproblems
    return sbproblems.key_of("update-step", name)


# ---------- steps: the checks ----------

def matches(value, c):
    if "is" in c:
        return value == c["is"] or str(value) == str(c["is"])
    return re.search(c["matches"], str(value), re.M) is not None if "matches" in c else True


def check_declared(c, cfg):
    fixed = sb.nix_settings()
    return c["key"] in fixed and matches(fixed[c["key"]], c)


def check_setting(c, cfg):
    return c["key"] in cfg and matches(cfg[c["key"]], c)


def check_option(c, cfg):
    o = (sb.read_json(OPTIONS, {}) or {})[c["name"]]     # KeyError: this version has no such option, so nobody can tell
    if "set" in c and bool(o["set"]) != c["set"]:
        return False
    return matches(o["value"], c) if "is" in c or "matches" in c else True


def check_file(c, cfg):
    try:
        with open(c["path"], encoding="utf-8", errors="replace") as f:
            return matches(f.read(4 << 20), c)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except IsADirectoryError:
        return "matches" not in c


def check_linked(c, cfg):
    return len(sb.boxes(cfg)) > 1


def check_main(c, cfg):
    import sbfed
    return sbfed.role(cfg) == "primary"


def check_command(c, cfg):
    r = subprocess.run([str(x) for x in c["run"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=COMMAND_S)
    if r.returncode not in (0, 1):
        raise ValueError(f"{c['run'][0]} ended with {r.returncode}")
    return r.returncode == 0


# name: (function, what it needs, what it may have). Every check also takes not = true. A new kind belongs here, with a test,
# before a shell line in a step does: a named check can't be quoted wrong and never changes anything
CHECKS = {
    "declared": (check_declared, {"key"}, {"is", "matches"}),   # a setting fixed in services.treehouse.settings
    "setting": (check_setting, {"key"}, {"is", "matches"}),     # a setting as it is in force
    "option": (check_option, {"name"}, {"set", "is", "matches"}),   # services.treehouse.NAME: chosen here, or its value
    "file": (check_file, {"path"}, {"matches"}),
    "linked": (check_linked, set(), set()),                     # this machine has others in its list
    "main": (check_main, set(), set()),                         # this is the main machine: a step to do once per group
    "command": (check_command, {"run"}, set()),                 # exit 0 yes, 1 no, anything else can't tell; root, 60 s
}


def holds(checks, cfg):
    """(True | False, "") when every check could be made, (None, why) when one couldn't: neither yes nor no."""
    out = True
    for c in checks:
        try:
            ok = bool(CHECKS[c["check"]][0](c, cfg))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
            return None, f"{c['check']}: {type(e).__name__} {str(e)[:120]}"
        out = out and ok is not bool(c.get("not"))
    return out, ""


# ---------- steps: this machine ----------

def evaluate(all_steps, was, cfg, now):
    """{name: {"state": "open" | "done", "since", "done"?, "error"?}} from the last answer. A step that never applied isn't
    in it; one that couldn't be judged keeps its state and says why."""
    out = {}
    for name, d in all_steps.items():
        old = was.get(name) if isinstance(was.get(name), dict) else {}
        if old.get("state") == "done":
            out[name] = old
            continue
        if old.get("state") != "open":
            need, why = holds(d["when"], cfg)
            if need is None:
                out[name] = {"state": "unknown", "since": old.get("since") or int(now), "error": why}
            if not need:
                continue
            old = {"state": "open", "since": int(now)}
        ok, why = holds(d["done"], cfg)
        out[name] = {"state": "done", "since": old["since"], "done": int(now)} if ok else \
            {"state": "open", "since": old["since"], **({"error": why} if why else {})}
    return out


def check(cfg, now=None, folder=None):
    """This machine's steps, looked at now and recorded (root). Steps a release no longer ships are forgotten."""
    was = (sb.read_json(STEPS, {}) or {}).get("steps") or {}
    now = int(now or time.time())
    got = evaluate(steps(folder), was, cfg, now)
    for name in got:
        if got[name]["state"] != (was.get(name) or {}).get("state"):
            sb.log_event("update_step", "root", step=name, state=got[name]["state"])
    sb.write_json(STEPS, {"v": 1, "ts": now, "steps": got}, mode=0o644)
    return got


def state():
    d = sb.read_json(STEPS, {}) or {}
    return d["steps"] if isinstance(d, dict) and isinstance(d.get("steps"), dict) else {}


def open_steps(got=None, folder=None):
    """[(name, step)] open on this machine, the oldest first."""
    got = state() if got is None else got
    known = steps(folder)
    return sorted(((n, known[n]) for n, s in got.items() if n in known and isinstance(s, dict) and s.get("state") == "open"),
                  key=lambda x: (got[x[0]].get("since") or 0, x[0]))


def seen(got, now, folder=None):
    """The open steps as what sbproblems.observe takes."""
    return [{"key": key_of(n), "kind": "update-step", "text": f"update step {n}: {d['title']}", "ts": int(now)}
            for n, d in open_steps(got, folder)]


def find(word, folder=None):
    """A step's name from its name, or from the (start of the) key of its problem; "" when there's none."""
    known = steps(folder)
    if word in known:
        return word
    hits = [n for n in known if re.fullmatch(r"[0-9a-f]{4,16}", word) and key_of(n).startswith(word)]
    return hits[0] if len(hits) == 1 else ""


def render(name, d, st=None):
    """One step for the agent that does it."""
    says = lambda c: ("not " if c.get("not") else "") + c["check"] + "".join(  # noqa: E731
        f" {k}={v}" for k, v in c.items() if k not in ("check", "not"))
    now = {"open": "to do on this machine", "done": "done on this machine", "unknown": "couldn't be judged here"}.get(
        (st or {}).get("state"), "not needed on this machine")
    return "\n\n".join([
        f"{d['title']}\n({name}, since {d['since']}; {now}" + (f": {st['error']}" if (st or {}).get("error") else "") + ")",
        "Why: " + d["why"].strip(), "What to do:\n" + d["do"].strip(), "What restarts: " + d["restarts"].strip(),
        "It has worked when this machine sees: " + "; ".join(says(c) for c in d["done"])
        + ".\nIt looks every hour, and at once with: box news --check",
        *(["Only a person can do the last part. Ask exactly this, once:\n" + d["ask"].strip()] if d["by"] == "person" else [])])
