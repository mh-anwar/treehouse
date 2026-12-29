"""Asking root to do something for this account, and the notes agents leave about the machine (`box issue`)."""

import fcntl
import json
import os
import re
import subprocess
import sys
import time

import sbagents
import sbcommon as sb
from sbboxcore import HOME, ME, fmt_ts


def shared_request(req, wait=60):
    """Drop a request for root in SHARED_DROP and wait for the answer (always a dict)."""
    rid = f"{os.getpid()}{int(time.time() * 1000)}{os.urandom(4).hex()}"
    path = os.path.join(sb.SHARED_DROP, f"{rid}.json")
    tmp = os.path.join(sb.SHARED_DROP, f".{rid}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(req, f)
        os.rename(tmp, path)  # the path unit only reacts to *.json, so it never sees a half-written file
    except OSError as e:
        if not wait:
            return {"ok": False}
        return {"ok": False, "error": provisioner_trouble(f"the machine couldn't take this request ({e.strerror or e})")}
    if not wait:  # fire and forget (e.g. "seen" receipts)
        return {"ok": True, "queued": True}
    reply = os.path.join(sb.SHARED_REPLIES, f"{rid}.json")
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            with open(reply) as f:
                res = json.load(f)  # root prunes replies after 10 min
            return res if isinstance(res, dict) else {"ok": False, "error": "The machine gave an answer this "
                                                      "command doesn't understand. Try again in a minute."}
        except (FileNotFoundError, ValueError):
            time.sleep(0.25)
    return {"ok": False, "error": provisioner_trouble(f"the machine didn't answer within {wait} seconds")}


def provisioner_trouble(what):
    """Plain words for "root's helper didn't answer": what happened, then what to do. The technical detail goes to
    the issue log for the owner, never to the person."""
    try:  # a repeat within 10 minutes is deduplicated, but it was logged the first time
        told = log_issue(f"box: root helper: {what} (sharedbox-provision.path / process-spool)", kind="broken",
                         auto=True) or issues_on()
    except Exception:  # noqa: BLE001 - never hide the real error behind a logging one
        told = False
    slow = "didn't answer" in what
    return (("The machine didn't answer in time." if slow else "The machine couldn't take this request right now.")
            + " Try again in a minute; " + ("the owner has been told." if told else
                                            "if it keeps happening, tell the owner."))


def admin_request(req, wait, wipe=False):
    """Drop a request for root (owner-only actions without sudo) and wait for its answer. wipe: the answer holds a
    secret, so its file (this account's, 0600, in a folder only root can delete from) is emptied once read."""
    rid = f"{os.getpid()}{int(time.time() * 1000)}{os.urandom(4).hex()}"
    path = os.path.join(sb.ADMIN_DROP, f"{rid}.json")
    tmp = os.path.join(sb.ADMIN_DROP, f".{rid}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(req, f)
        os.rename(tmp, path)  # the path unit only reacts to *.json, so it never sees a half-written file
    except OSError as e:
        sys.exit(provisioner_trouble(f"the machine couldn't take this request ({e.strerror or e})"))
    reply = os.path.join(sb.ADMIN_REPLIES, f"{rid}.json")
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            with open(reply) as f:
                res = json.load(f)
        except (FileNotFoundError, ValueError):
            time.sleep(0.25)
            continue
        if wipe:
            try:
                open(reply, "w").close()   # root removes the empty file later
            except OSError:
                pass
        return res
    sys.exit(provisioner_trouble(f"the machine didn't answer within {wait} seconds"))


# ---------- issues (agents log friction; the owner reads everyone's) ----------

ISSUES_FILE = os.path.join(HOME, sb.ISSUES_REL)
ISSUES_MAX_BYTES = 1 << 20
AUTO_STATE = os.path.join(HOME, ".sharedbox", "auto-issues.json")
AGENT_COMMS = sbagents.AGENT_COMMS  # lib/sbagents.py: the list every part of treehouse shares


def which_agent():
    """Best guess at the coding agent this runs under (env first, then the process tree)."""
    if os.environ.get("CLAUDECODE"):
        return "claude"
    if os.environ.get("AI_AGENT"):
        return os.environ["AI_AGENT"].split("_")[0][:40]
    for k, name in (("CODEX_SANDBOX", "codex"), ("CODEX_THREAD_ID", "codex"),
                    ("GEMINI_CLI", "gemini"), ("OPENCODE", "opencode")):
        if os.environ.get(k):
            return name
    pid = os.getppid()
    for _ in range(12):
        try:
            with open(f"/proc/{pid}/stat") as f:
                st = f.read()
            comm = st[st.index("(") + 1:st.rindex(")")]
            pid = int(st[st.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            break
        for k, name in AGENT_COMMS.items():
            if comm.startswith(k):
                return name
        if pid <= 1:
            break
    return "human" if sys.stdin.isatty() else "unknown"


ISSUES_PER_DAY = 25


ISSUES_OFF = os.path.join(HOME, ".sharedbox", "issues-off")  # this account turned problem reports off


def issues_on():
    return not os.path.exists(ISSUES_OFF)


def set_issues(on):
    """Problem reports on or off for this account (the dashboard's Account tab, `box issue on|off`)."""
    if on:
        try:
            os.unlink(ISSUES_OFF)
        except FileNotFoundError:
            pass
        return "Problem reports are on. Your agents note what slowed them down; the owner reads the notes."
    os.makedirs(os.path.dirname(ISSUES_OFF), mode=0o700, exist_ok=True)
    with open(ISSUES_OFF, "w") as f:
        f.write("off\n")
    return "Problem reports are off. Your agents won't note anything for the owner."


def log_issue(text, kind="other", auto=False, dedupe_s=600):
    """Append one issue; skip exact repeats from the last `dedupe_s` seconds. True if written."""
    text = " ".join(text.split())[:2000]
    if not text or not issues_on():
        return False
    now = time.time()
    mine = read_my_issues()
    norm = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    recent = [r for r in mine if now - r.get("ts", 0) < dedupe_s]
    if any(re.sub(r"[^a-z0-9]+", " ", str(r.get("text", "")).lower()).strip() == norm for r in recent):
        return False
    if sum(1 for r in mine if now - r.get("ts", 0) < 86400) >= ISSUES_PER_DAY:  # an agent stuck in a loop
        return False
    cwd = os.getcwd() if os.path.exists(".") else ""
    rec = {"ts": round(now), "kind": kind if kind in sb.ISSUE_KINDS else "other", "text": text,
           "agent": which_agent(), "cwd": cwd, "auto": auto,
           "session": os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
           or os.environ.get("T3CODE_THREAD_ID") or ""}
    os.makedirs(os.path.dirname(ISSUES_FILE), mode=0o700, exist_ok=True)
    fd = os.open(ISSUES_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(rec) + "\n")
        size = f.tell()
    if size > ISSUES_MAX_BYTES:  # keep the newest half
        with open(ISSUES_FILE, "rb") as f:
            f.seek(size - ISSUES_MAX_BYTES // 2)
            f.readline()
            tail = f.read()
        tmp = ISSUES_FILE + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as f:
            f.write(tail)
        os.replace(tmp, ISSUES_FILE)
    return True


def read_my_issues(since=0):
    out = []
    try:
        with open(ISSUES_FILE, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r.get("ts", 0) >= since:
                        out.append(r)
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def memory_note(d, limit):
    """The note about processes stopped for memory, "" when there is nothing to tell. d: how much the account's counters
    grew: `oom_kill` processes stopped, `oom` limits reached anywhere inside the account, `oom_own` the account's own. A
    job stopped at a limit set for that job alone (`heavy`, a container) isn't one: whoever started it is told there."""
    if d["oom_kill"] <= 0:
        return ""
    if d["oom_own"] > 0:
        return f"{d['oom_kill']} process(es) of {ME.pw_name} were OOM-killed (hard RAM limit {limit})"
    if d["oom_kill"] > d["oom"]:
        return (f"{d['oom_kill'] - d['oom']} process(es) of {ME.pw_name} were stopped because the whole machine ran out "
                "of memory (no limit of the account was reached)")
    return ""


def auto_issues():
    """Log slowdowns the agent can't see itself: RAM soft-limit throttling, CPU throttling, OOM kills.

    Called at session start (`box status --agent`); at most one entry per signal per day.
    """
    path = sb.slice_path(ME.pw_uid)
    cur = {}
    try:
        with open(os.path.join(path, "memory.events")) as f:
            ev = dict(l.split() for l in f if l.strip())
        with open(os.path.join(path, "memory.events.local")) as f:
            own = dict(l.split() for l in f if l.strip())
        # memory.events includes jobs hitting their own limits even when the account has none.
        cur["mem_high_own"] = int(own.get("high", 0))
        cur["oom_kill"] = int(ev.get("oom_kill", 0))
        cur["oom"], cur["oom_own"] = int(ev.get("oom", 0)), int(own.get("oom", 0))
        with open(os.path.join(path, "cpu.stat")) as f:
            cs = dict(l.split() for l in f if l.strip())
        cur["throttled_usec"] = int(cs.get("throttled_usec", 0))
    except (OSError, ValueError):
        return
    st = sb.read_json(AUTO_STATE, {}) or {}
    prev, last = st.get("counters"), st.get("logged", {})
    now = time.time()
    if prev:
        cg = sb.read_cgroup(path) or {}
        high = cur["mem_high_own"]
        before = prev.get("mem_high_own", high)  # older versions saved only the inclusive count
        d_high = high - before if high >= before else high  # counter reset on restart
        keys = ("oom_kill", "oom", "oom_own")
        was = prev if "oom" in prev else cur          # counted by an older version: its kills can't be told apart
        if any(cur[k] < was.get(k, 0) for k in keys):  # they count from 0 again after a restart
            was = {}
        d_oom = {k: cur[k] - was.get(k, 0) for k in keys}
        d_thr = (cur["throttled_usec"] - prev.get("throttled_usec", 0)) / 1e6
        found = []
        oom = memory_note(d_oom, sb.size_text(cg.get("mem_max")) if cg.get("mem_max") else "max")
        if oom:
            found.append(("oom", "limit", oom))
        if d_high > 100:
            found.append(("mem_high", "slow", f"RAM soft limit hit {d_high} times since last session "
                          f"(memory.high {sb.size_text(cg.get('mem_high')) if cg.get('mem_high') else 'max'}, "
                          f"now using {sb.size_text(cg.get('mem', 0))}); processes were throttled"))
        if d_thr > 60:
            found.append(("cpu", "slow", f"CPU quota throttled processes for {d_thr / 60:.0f} min since "
                          "last session"))
        for key, kind, text in found:
            if now - last.get(key, 0) > 86400:
                if log_issue(text, kind, auto=True):
                    last[key] = now
    os.makedirs(os.path.dirname(AUTO_STATE), mode=0o700, exist_ok=True)
    sb.write_json(AUTO_STATE, {"counters": cur, "logged": last}, mode=0o600)


def cmd_issue(a):
    text = " ".join(a.text).strip()
    if text in ("on", "off"):
        print(set_issues(text == "on"))
        return
    if not issues_on():
        print("Problem reports are off for this account; nothing logged. Keep working around it.")
        return
    if not text:
        sys.exit('usage: box issue [--kind slow|broken|missing|limit|confusing|other] "what happened, '
                 'what you tried, what it cost"')
    if log_issue(text, a.kind, dedupe_s=600):
        print(f"Logged to {ISSUES_FILE}. The owner reviews these. Keep working around it.")
    else:
        print("already logged in the last 10 minutes; not repeated.")


def cmd_report_bug(a):
    """A bug in treehouse itself: report it upstream (lib/sbreport.py scrubs and sends it)."""
    args = [sys.executable, "-I", os.path.join(sb.LIB_DIR, "sbreport.py"), *a.text]
    for flag, val in (("--log", a.log), ("--title", a.title)):
        if val:
            args += [flag, val]
    args += [f"--sign-as={a.sign_as}"] if a.sign_as is not None else []
    args += ["--dry-run"] if a.dry_run else []
    args += ["--send"] if a.send else []
    sys.exit(subprocess.run(args).returncode)


def cmd_issues(a):
    rows = read_my_issues(time.time() - a.days * 86400)
    if a.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print(f"no issues logged in the last {a.days} days ({ISSUES_FILE})")
    for r in rows:
        print(f"{fmt_ts(r.get('ts', 0))}  [{r.get('kind', '?')}]{' (auto)' if r.get('auto') else ''} "
              f"{r.get('agent', '?')}: {sb.printable(r.get('text', ''))}")
