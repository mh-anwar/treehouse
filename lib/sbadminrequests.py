"""`box request`: friends ask, root installs packages itself or asks the owner."""

import grp
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time

import sbcommon as sb
from sbadmincore import account_lock, add_notice, die, fmt_t, read_untrusted, run
from sbadminaccounts import FriendError

REQUESTS_JSON = os.path.join(sb.STATE_DIR, "requests.json")  # 0640 root:sharedbox: open requests for the dashboard
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")


# ---------- `box request`: friends ask, root installs packages itself or asks the owner ----------

# Friends drop REQUESTS/<id>.txt (free text) or <id>.json ({"install": [...], "why": ...}); the file's owner is
# who asked. sharedbox-requests.service (its .path unit watches the drop) moves each into REQ_DB (root-only) and
# deletes the file, then: a package goes straight into the asker's own Nix profile (no root, nothing on anyone else's
# PATH; docs/nixos.md section 4), unless REQUEST_NEVER names it; anything else goes to the request agent
# (lib/sbreqagent.py), which does it, closes it as already done, declines it, or leaves it for the
# owner, who gets one email per request and answers through their agent (`box friends requests ...`). Every
# outcome goes into the friend's agent notices and their own status file (`box request status`); what the agent
# did reaches the owner in the hourly FYI email.

REQ_DB = os.path.join(sb.STATE_DIR, "requests-db.json")
REQ_LOCK = os.path.join(sb.STATE_DIR, ".requests.lock")
REQ_WORKER_LOCK = os.path.join(sb.STATE_DIR, ".requests-worker.lock")
RETRY_S = (3600, 6 * 3600, 24 * 3600)   # with the problem agent on: when something didn't work, tried again after this
REQ_WAIT_DAYS = 14                      # a question to the owner nobody answered closes after this
REQ_OPEN = ("new", "queued", "installing", "approved", "reviewing", "waiting")
REQ_KEEP_DAYS = 30
REQ_INSTALL_TIMEOUT = 1800
FYI_EVERY = 3600
MAIL_WITHIN = 3 * 86400   # an unsent request older than this is only listed, not sent


class _Locked:
    def __init__(self, path, block=True):
        self.path, self.block, self.f = path, block, None

    def __enter__(self):
        import fcntl
        self.f = os.fdopen(sb.open_lock(self.path), "r+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.block else fcntl.LOCK_NB))
        except BlockingIOError:
            self.f.close()
            self.f = None
        return self.f is not None

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


def req_db():
    db = sb.read_json(REQ_DB, {}) or {}
    db.setdefault("requests", {})
    db.setdefault("fyi", [])
    return db


def req_save(db):
    cut = time.time() - REQ_KEEP_DAYS * 86400
    db["requests"] = {k: r for k, r in db["requests"].items()
                      if r.get("state") in REQ_OPEN or r.get("updated", r.get("ts", 0)) > cut}
    sb.write_json(REQ_DB, db, mode=0o600)


def req_update(fn):
    """Read-modify-write REQ_DB under its lock; returns fn(db)."""
    with _Locked(REQ_LOCK):
        db = req_db()
        out = fn(db)
        req_save(db)
        return out


def req_public(r):
    """What the owner and the friend see of a record."""
    keys = ("id", "user", "kind", "packages", "why", "text", "ts", "state", "reason", "updated", "by", "auto",
            "installed")
    return {k: r.get(k) for k in keys if r.get(k) not in (None, [], "")}


def req_summary(r):
    if r.get("kind") == "install":
        return "install " + " ".join(r.get("packages") or []) + (f" ({r['why']})" if r.get("why") else "")
    return r.get("text") or ""


PKG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,99}")  # a nixpkgs attribute (R, SDL2, python3Packages.requests)


def req_ingest(cfg):
    """Move every dropped request file into REQ_DB; each file is deleted whatever it holds. Returns new ids."""
    try:
        names = os.listdir(sb.REQUESTS)
    except FileNotFoundError:
        return []
    found = []
    for fn in sorted(names):
        p = os.path.join(sb.REQUESTS, fn)
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        if fn.startswith(".") and time.time() - st.st_mtime < 600:
            continue  # `box request` is still writing it (it renames it into place when done)
        raw = read_untrusted(p, st.st_uid, 8192) if stat.S_ISREG(st.st_mode) else None
        try:
            os.unlink(p)
        except OSError:
            continue
        try:
            user = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            continue
        if raw is None or fn.startswith(".") or not fn.endswith((".txt", ".json")):
            continue
        stem = fn.rsplit(".", 1)[0]
        rec = {"user": user, "ts": int(st.st_mtime), "state": "new", "updated": int(time.time())}
        req = None
        if fn.endswith(".json"):
            try:
                req = json.loads(raw)
            except ValueError:
                req = None
        if isinstance(req, dict) and isinstance(req.get("install"), list) and req["install"]:
            pkgs = [str(x).strip() for x in req["install"]][:20]
            rec.update(kind="install", packages=pkgs, why=sb.printable(str(req.get("why") or ""))[:300])
            bad = [x for x in pkgs if not PKG_RE.fullmatch(x)]
            if bad:
                rec.update(kind="text", text=sb.printable("install " + " ".join(pkgs))[:300],
                           packages=[], reason="not valid package names: " + " ".join(map(sb.printable, bad))[:200])
        else:
            text = req.get("text") if isinstance(req, dict) else raw
            rec.update(kind="text", text=sb.printable(" ".join(str(text or "").split()))[:1000])
        found.append((stem, rec))

    def put(db):
        ids = []
        for stem, rec in found:
            rid = stem if REQUEST_ID_RE.fullmatch(stem) else f"{rec['user']}-{rec['ts']}"
            base, n = rid, 2
            while rid in db["requests"]:
                rid, n = f"{base}-{n}", n + 1
            db["requests"][rid] = dict(rec, id=rid)
            ids.append(rid)
            sb.log_event("request_filed", rec["user"], id=rid, what=req_summary(rec)[:200])
        return ids
    return req_update(put) if found else []


def never_installed(cfg, names):
    """The names REQUEST_NEVER matches."""
    import fnmatch
    globs = [g for g in re.split(r"[\s,]+", cfg.get("REQUEST_NEVER") or "") if g]
    return [n for n in names if any(fnmatch.fnmatchcase(n.lower(), g.lower()) for g in globs)]


def req_check(cfg, rec):
    """Decide a package request: ("install", names, "") / ("waiting", [], why) / ("unknown", [], why), which closes it
    without bothering the owner. A requested package goes into the requester's own Nix profile (no root, no system change, nothing
    on anyone else's PATH), so it needs no approval; REQUEST_NEVER still holds, and the name must exist in nixpkgs.
    docs/nixos.md section 4."""
    pkgs = [p for p in (rec.get("packages") or []) if p]
    if not pkgs:
        return "waiting", [], "no packages named"
    odd = [p for p in pkgs if not PKG_RE.fullmatch(p)]
    if odd:
        return "unknown", [], f"{' '.join(odd)} isn't a package name"
    never = never_installed(cfg, pkgs)
    if never:
        return "unknown", [], f"{' '.join(never[:5])} is never installed on request"
    missing = [p for p in pkgs if run(["nix", "--extra-experimental-features", "nix-command flakes", "eval", "--raw",
                                       f"nixpkgs#{p}.name"], check=False,
                                      capture_output=True, text=True, timeout=120).returncode != 0]
    if missing:
        return "unknown", [], (f"no package {' '.join(missing)} in nixpkgs; check the exact name "
                               "(nix search nixpkgs NAME) and request that instead")
    return "install", pkgs, ""


# Run this as the asker. Only the user's process follows links in the profile.
PROFILE_CHECK = """
import json, os, subprocess, sys
from pathlib import Path
doc = json.loads(subprocess.check_output(["nix", "--extra-experimental-features", "nix-command flakes",
                                         "profile", "list", "--json"]))
home = Path.home()
bins = [home / ".nix-profile/bin", home / ".local/state/nix/profile/bin"]
for name in sys.argv[1:]:
    paths = [Path(p) for entry in doc["elements"].values()
             if entry.get("active", True) and entry.get("attrPath", "").split(".", 2)[-1] == name
             for p in entry.get("storePaths", [])]
    if not paths or not all(path.exists() for path in paths):
        sys.exit(1)
    for path in paths:
        for command in (path / "bin").glob("*"):
            if command.is_file() and os.access(command, os.X_OK):
                if not any((folder / command.name).is_file() and (folder / command.name).samefile(command)
                           for folder in bins):
                    sys.exit(2)
"""


def nix_error(text):
    """What went wrong, in one line, from Nix's output. Its last line says nothing: after a refusal comes a page of ways around it."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    m = re.search(r"Refusing to evaluate package '([^']+)'.*? because it (is marked as insecure|has an unfree license[^\n]*)", text, re.S)
    if m and "insecure" in m[2]:
        known = re.search(r"Known issues:\s*\n(.*?)(?:\n\s*\n|\Z)", text[m.end():], re.S)
        why = " ".join(known[1].split()).removeprefix("- ") if known else ""
        return (f"{m[1]} has known security problems, so Nix refuses it" + (f": {why}" if why else ""))[:400]
    if m:
        return f"{m[1]} isn't free software, and Nix refuses it without a permission in this machine's configuration"
    errors = [e.strip() for e in re.findall(r"^\s*error:[ \t]*(\S.*)$", text, re.M)]
    return (errors or [ln.strip() for ln in text.splitlines() if ln.strip()] or ["Nix gave no reason"])[-1][:300]


def req_install(names, user):
    """Into the user's own Nix profile, as that user. (ok, error or note)."""
    if not user or user == "root":
        return False, ("system-wide packages come from this machine's NixOS configuration: add them to "
                       "/etc/nixos/treehouse-packages.json and run treehouse-switch")
    try:
        r = run(["runuser", "-u", user, "--", "nix", "--extra-experimental-features", "nix-command flakes", "profile",
                 "install", *[f"nixpkgs#{n}" for n in names]],
                check=False, capture_output=True, text=True, timeout=REQ_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"the install took over {REQ_INSTALL_TIMEOUT // 60} minutes and was stopped"
    if r.returncode != 0:
        return False, nix_error(r.stderr or r.stdout or "")
    try:
        verify = run(["runuser", "-u", user, "--", sys.executable, "-I", "-c", PROFILE_CHECK, *names],
                     check=False, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "Nix finished but checking the profile timed out"
    if verify.returncode:
        return False, "Nix finished but the package or its commands are missing from your profile on this machine"
    return True, "installed and checked in your Nix profile on this machine"


def req_finish(cfg, rid, state, reason="", by=None, installed=None, auto=None):
    """Set a record's outcome, tell the friend's agents, refresh the views."""
    def upd(db):
        r = db["requests"].get(rid)
        if not r:
            return None
        r.update(state=state, reason=reason, updated=int(time.time()))
        if by:
            r["by"] = by
        if installed is not None:
            r["installed"] = installed
        if auto is not None:
            r["auto"] = auto
        if state == "installed" and auto:
            db["fyi"].append({"user": r["user"], "packages": installed or [], "ts": int(time.time())})
        return dict(r)
    r = req_update(upd)
    if not r:
        return None
    close_question(cfg, r)
    what = req_summary(r)
    msg = {"installed": (f"{' '.join(r.get('packages') or [])} is installed now (your `box request`)"
                         + (f"; {reason}" if reason else "") + "."),
           "done": (f"Your `box request` is done: {what}" + (f" ({reason})" if reason else "")
                    if by == "agent" else f"The owner marked your `box request` as done: {what}"),
           "declined": (f"Your `box request` was not installed: {what} ({reason})" if by == "auto" else
                        f"Your `box request` was declined: {what}" + (f" ({reason})" if reason else "")
                        if by == "agent" else
                        f"The owner declined your `box request`: {what}" + (f" ({reason})" if reason else "")),
           "failed": f"Your `box request` ({what}) failed: {reason}. The owner has been told."}.get(state)
    if msg and r.get("user") in sb.friend_users():
        add_notice(r["user"], "request-" + state, msg)
    sb.log_event("request_" + state, r.get("user"), id=rid, by=by or "auto", what=what[:200],
                 **({"reason": reason} if reason else {}))
    return r


def write_request_views(cfg, db=None):
    """The open requests for the owner dashboard (REQUESTS_JSON, 0640 root:sharedbox), and each friend's own
    requests in USER_STATE/<user>/requests.json (0640 root:<their group>) for `box request status`."""
    db = db or req_db()
    recs = sorted(db["requests"].values(), key=lambda r: r.get("ts", 0))
    open_ = [req_public(r) for r in recs if r.get("state") in REQ_OPEN]
    try:
        owner, mode = (0, grp.getgrnam(cfg["SERVICE_USER"]).gr_gid), 0o640
    except KeyError:
        owner, mode = None, 0o600
    if (sb.read_json(REQUESTS_JSON, {}) or {}).get("requests") != open_:
        sb.write_json(REQUESTS_JSON, {"generated": int(time.time()), "requests": open_}, mode=mode, owner=owner)
    by_user = {}
    for r in recs:
        by_user.setdefault(r.get("user"), []).append(req_public(r))
    for user in set(by_user) | {u for u in sb.friend_users()}:
        try:
            pw = pwd.getpwnam(user)
        except (KeyError, TypeError):
            continue
        d = os.path.join(sb.USER_STATE, user)
        path = os.path.join(d, "requests.json")
        mine = by_user.get(user, [])
        if not mine and not os.path.exists(path):
            continue
        if (sb.read_json(path, {}) or {}).get("requests") == mine:
            continue
        os.makedirs(d, mode=0o755, exist_ok=True)
        if not os.path.islink(d):
            sb.write_json(path, {"requests": mine}, mode=0o640, owner=(0, pw.pw_gid))


def req_link(cfg):
    return "ask your agent: box friends requests"


def req_mail_owner(cfg):
    """One email per request that needs the owner (never twice), and the hourly FYI of automatic installs.
    A request that waited longer than MAIL_WITHIN unsent (messages were only set up later) stays on the dashboard:
    telling the owner about it weeks later is only confusing."""
    import sbmail
    if not sbmail.configured(cfg):
        return

    def pick(db):
        todo = [dict(r) for r in db["requests"].values() if r.get("state") == "waiting" and not r.get("mailed")]
        for r in todo:
            db["requests"][r["id"]]["mailed"] = int(time.time())  # before sending: at most one email each
        todo = [r for r in todo if time.time() - (r.get("ts") or 0) < MAIL_WITHIN]
        fyi = []
        if db["fyi"] and time.time() - db.get("last_fyi", 0) >= FYI_EVERY:
            fyi, db["fyi"], db["last_fyi"] = db["fyi"], [], int(time.time())
        return todo, fyi
    todo, fyi = req_update(pick)
    link = req_link(cfg)
    if todo:
        lines = []
        for r in todo:
            lines.append(f"{r['user']} asked (box request): {req_summary(r)}\n"
                         + (f"  Why it wasn't done automatically: {r['reason']}\n" if r.get("reason") else "")
                         + f"  {'Approve installs it' if r.get('kind') == 'install' else 'Your agent can do it'}"
                         f" (ask your agent: \"handle {r['user']}'s request {r['id']}\"), or Done / Decline.\n")
        extra = f" (+{len(todo) - 1} more)" if len(todo) > 1 else ""
        try:
            sbmail.send(cfg, f"{todo[0]['user']} asked: {req_summary(todo[0])[:60]}{extra}",
                        "\n".join(lines) + f"\nTo answer, {link}\n")
        except Exception as e:  # noqa: BLE001 - mail trouble never blocks the provisioner
            print(f"request mail failed: {e!r}", file=sys.stderr)
    if fyi:
        def line(f):
            when = time.strftime('%a %H:%M', time.localtime(f['ts']))
            if f.get("agent"):
                return f"- {f['user']} ({when}): {f.get('summary') or f.get('outcome')}"
            if f.get("outcome") == "declined":
                return f"- {f['user']}: NOT installed {' '.join(f['packages'])} ({when}): {f.get('why', '')}"
            return f"- {f['user']}: installed {' '.join(f['packages'])} ({when})"
        lines = [line(f) for f in fyi]
        n_in = sum(len(f.get('packages') or []) for f in fyi if f.get("outcome") != "declined" and not f.get("agent"))
        n_out = sum(1 for f in fyi if f.get("outcome") == "declined" and not f.get("agent"))
        n_ag = sum(1 for f in fyi if f.get("agent"))
        subj = ", ".join(x for x in (f"installed {n_in} requested package(s)" if n_in else "",
                                     f"declined {n_out}" if n_out else "",
                                     f"the request agent handled {n_ag}" if n_ag else "") if x)
        try:
            if not sb.notify_now(cfg, f"requests: {subj}", "\n".join(lines), "routine"):
                return   # NOTIFY=quiet: in the daily digest
            sbmail.send(cfg, f"FYI: {subj}",
                        "Handled automatically for `box request` (the rules and the request agent):\n"
                        + "\n".join(lines) + "\n\nNothing to do. Installed packages are only in that person's own Nix profile.\n"
                        "Want one that was declined? Ask your agent to approve it: box friends requests --all\n")
        except Exception as e:  # noqa: BLE001
            print(f"request FYI mail failed: {e!r}", file=sys.stderr)


def req_mail_failed(cfg, r, why):
    """One FYI to the owner: they approved it, it couldn't be installed, the request is closed (no button to press)."""
    import sbmail
    if not sbmail.configured(cfg):
        return
    if not sb.notify_now(cfg, f"couldn't install for {r['user']}: {' '.join(r.get('packages') or [])}", why, "routine"):
        return
    try:
        sbmail.send(cfg, f"Couldn't install for {r['user']}: {' '.join(r.get('packages') or [])}"[:90],
                    f"You approved {r['user']}'s request ({req_summary(r)}), but it can't be installed:\n  {why}\n\n"
                    f"The request is closed and {r['user']}'s agent has been told why. Nothing to do.\n")
    except Exception as e:  # noqa: BLE001 - mail trouble never blocks the provisioner
        print(f"request mail failed: {e!r}", file=sys.stderr)


# ---------- with the problem agent on: an agent decides, the owner hears only a real question ----------

def req_near(names):
    """nixpkgs packages like these names, for the agent to choose from ("p7zip-full" -> p7zip). "" when it finds none."""
    out = []
    for n in names[:3]:
        word = max(re.split(r"[^A-Za-z0-9]+", n), key=len, default="")[:30]
        if len(word) < 3:
            continue
        try:
            r = run(["nix", "--extra-experimental-features", "nix-command flakes", "search", "--json", "nixpkgs", word],
                    check=False, capture_output=True, text=True, timeout=300)
            hits = json.loads(r.stdout or "{}")
        except (subprocess.TimeoutExpired, OSError, ValueError):
            continue
        rows = [(k.split(".", 2)[-1], sb.printable(str(v.get("description") or ""))[:80]) for k, v in hits.items()]
        rows.sort(key=lambda x: (x[0].count("."), not x[0].lower().startswith(word.lower()), len(x[0])))
        out += [f"- {a}: {d}" for a, d in rows[:12]]
    return "\n".join(out)


def req_sweep(cfg, now=None):
    """Requests that wait: one that didn't work is tried again (RETRY_S), one that waited for the owner under the old
    rules is decided now, the same request made twice is one, and a question nobody answered in REQ_WAIT_DAYS closes."""
    now = int(now or time.time())

    def go(db):
        ended, seen = [], {}
        for r in sorted(db["requests"].values(), key=lambda r: -r.get("ts", 0)):
            if r.get("state") not in ("new", "waiting"):
                continue
            same = (r.get("user"), tuple(sorted(r.get("packages") or [])), r.get("text") or "")
            if same in seen:
                ended.append((r["id"], "done", "the same request was made again later"))
                continue
            seen[same] = 1
            if r["state"] == "new":
                continue
            if r.get("asked"):
                if now - r["asked"] > REQ_WAIT_DAYS * 86400:
                    ended.append((r["id"], "declined", "nobody answered this in two weeks; ask again if it's still needed"))
            elif not r.get("retry") or now >= r["retry"]:
                r.update(state="new", updated=now)
        return ended
    for rid, state, why in req_update(go):
        req_finish(cfg, rid, state, why, by="agent")


def req_stuck(cfg, rid, why, about="", summary=""):
    """What the agent couldn't settle. A real question goes to the owner, once and in plain words. Anything else is
    tried again later, and after the last try the asker hears why, with what they can do."""
    r = req_db()["requests"].get(rid) or {}
    now = int(time.time())
    if about:
        told = ask_the_owner(cfg, r, summary or why)
        if told:
            req_update(lambda db: db["requests"][rid].update(state="waiting", asked=now, reason=why[:300], mailed=now,
                                                             updated=now, question=told if isinstance(told, str) else ""))
            return
        why = "the owner couldn't be reached"
    n = int(r.get("tries") or 0)
    if n < len(RETRY_S):
        req_update(lambda db: db["requests"][rid].update(state="waiting", tries=n + 1, retry=now + RETRY_S[n],
                                                         reason=why[:300], mailed=now, updated=now))
    else:
        req_finish(cfg, rid, "declined", f"{why[:300]}. Install it in your own home instead, or ask for something that does "
                                         "the same", by="agent")


def close_question(cfg, r):
    """The request is answered: the message that asked the owner about it is done, unless it also asks for another one."""
    import sbmsg
    q, own = r.get("question"), sb.owner_account(cfg)
    if q and own and not any(o.get("question") == q and o.get("state") in REQ_OPEN and o.get("id") != r.get("id")
                             for o in req_db()["requests"].values()):
        try:
            sbmsg.mark_done(own.pw_name, [q], as_root=os.geteuid() == 0)
        except (sbmsg.MsgError, OSError) as e:
            print(f"request {r.get('id')}: {e!r}", file=sys.stderr)


def ask_the_owner(cfg, r, text):
    """One plain question, where the owner looks: the main machine's inbox, else this machine's. The message's id when it's
    in this machine's, True when another machine took it, False when nobody did."""
    import sbfed
    import sbmsg
    own = sb.owner_account(cfg)
    if not own:
        return False
    mine = r.get("user") == own.pw_name
    title = "One of your agents asks for something" if mine else f"{r.get('user')} asks for something"[:60]
    body = (f"{sb.printable(text).rstrip('.')}. Tell any agent: yes or no to "
            + ("my agent's request." if mine else f"{r.get('user')}'s request."))
    if sbfed.role(cfg) != "primary":
        req = {"id": f"request:{r.get('id')}", "kind": "decision", "title": title, "text": body}
        try:
            if subprocess.run([os.path.join(sb.LIB_DIR, "sharedbox-recovery"), "emergency"], input=json.dumps(req), text=True,
                              stdout=subprocess.DEVNULL, timeout=120).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        return sbmsg.deliver_system(own.pw_name, title, {"context": body, "via": "requests"}, level="high",
                                    as_root=os.geteuid() == 0)["id"]
    except (sbmsg.MsgError, OSError) as e:
        print(f"request {r.get('id')}: {e!r}", file=sys.stderr)
        return False


def process_requests(cfg):
    """sharedbox-requests.service: ingest, decide, install (one at a time), tell everyone. Loops until idle."""
    with _Locked(REQ_WORKER_LOCK, block=False) as got:
        if not got:
            return
        deciding = sb.problem_agent(cfg)
        if deciding:
            req_sweep(cfg)
        for _ in range(100):
            req_ingest(cfg)
            db = req_db()
            work = [r for r in db["requests"].values() if r.get("state") in ("new", "approved")]
            if not work:
                break
            for r in sorted(work, key=lambda r: r.get("ts", 0)):
                owner_ok = r["state"] == "approved"
                if r.get("kind") != "install":
                    req_agent(cfg, r)
                    write_request_views(cfg)
                    continue
                verdict, names, why = req_check(cfg, r)
                if deciding and verdict != "install" and not owner_ok:   # another name, or something that does the same
                    req_agent(cfg, dict(r, reason=why, near=req_near(r.get("packages") or []) if "in nixpkgs" in why else ""))
                elif verdict == "unknown":
                    req_finish(cfg, r["id"], "declined", why, by="auto")
                    if owner_ok:
                        req_mail_failed(cfg, r, why)
                elif verdict == "waiting":
                    if owner_ok:  # the owner said yes but it still can't be installed: close it and tell them
                        # once. Putting it back to "waiting" re-emailed them on every approve, forever.
                        req_finish(cfg, r["id"], "declined", f"approved, but it can't be installed: {why}", by="auto")
                        req_mail_failed(cfg, r, why)
                    else:  # the rules don't settle it: the request agent decides
                        req_update(lambda db, rid=r["id"], why=why: db["requests"][rid].update(reason=why))
                        req_agent(cfg, dict(r, reason=why))
                else:
                    req_update(lambda db, rid=r["id"]: db["requests"][rid].update(state="installing"))
                    write_request_views(cfg)
                    ok, err = req_install(names, user=r.get("user"))
                    if ok:
                        req_finish(cfg, r["id"], "installed", err, by=r.get("by"), installed=names,
                                   auto=not owner_ok)
                    elif owner_ok:  # already approved once: approving again would fail the same way
                        req_finish(cfg, r["id"], "declined", f"approved, but the install failed: {err}", by="auto")
                        req_mail_failed(cfg, r, f"the install failed: {err}")
                    elif deciding:
                        req_stuck(cfg, r["id"], f"the install failed: {err}")
                    else:  # back to the owner, with the reason
                        req_update(lambda db, rid=r["id"], err=err: db["requests"][rid].update(
                            state="waiting", reason=f"the install failed: {err}", mailed=0))
                write_request_views(cfg)
        write_request_views(cfg)
        if not deciding:
            req_mail_owner(cfg)


def req_agent_runs_today(db):
    cut = time.time() - 86400
    return sum(1 for r in db["requests"].values() if r.get("agent_ts", 0) > cut)


def req_agent(cfg, r):
    """Hand one request to the request agent and carry out its answer. Anything it can't settle waits for the
    owner (state "waiting", emailed once by req_mail_owner), exactly as without the agent."""
    import sbreqagent
    rid = r["id"]
    deciding = sb.problem_agent(cfg)
    own = sb.owner_account(cfg) if deciding else None
    r = dict(r, owner=bool(own) and r.get("user") == own.pw_name)

    def wait(why, about="", summary=""):
        if deciding:
            return req_stuck(cfg, rid, why, about, summary)
        req_update(lambda db: db["requests"][rid].update(state="waiting", reason=why[:300], mailed=0,
                                                         updated=int(time.time())))

    if not deciding and not sb.cfg_bool(cfg, "REQUEST_AGENT"):
        return wait(r.get("reason") or "the request agent is off")
    cap = sb.cfg_int(cfg, "REQUEST_AGENT_DAILY")
    if cap and req_agent_runs_today(req_db()) >= cap:
        return wait(f"the request agent already reviewed {cap} requests today")
    req_update(lambda db: db["requests"][rid].update(state="reviewing", agent_ts=int(time.time()),
                                                     updated=int(time.time())))
    write_request_views(cfg)
    ans, err = sbreqagent.review(cfg, r)
    if not ans:
        sb.log_event("request_agent_failed", r.get("user"), id=rid, why=err[:200])
        return wait(err)
    req_update(lambda db: db["requests"][rid].update(agent=ans))
    sb.log_event("request_agent", r.get("user"), id=rid, decision=ans["decision"], summary=ans["summary"][:200])
    dec, reason = ans["decision"], ans["reason"]

    def again(why):
        """What it wanted isn't allowed or doesn't exist: it gets one more turn to find another way."""
        if deciding and not r.get("second"):
            return req_agent(cfg, dict(r, second=True, reason=f"you answered already, but {why}. Find another way, or decline "
                                                              "and say what they can do themselves"))
        return wait(why)
    if dec == "ask_owner" and deciding:
        if ans.get("owner_about"):
            return wait(reason, ans["owner_about"], ans["summary"])
        return again("this isn't about money, a friend's access, deleting something or a real security risk, so the owner "
                     "isn't asked")
    if dec == "ask_owner":
        return wait(f"the request agent asks you: {reason}")
    if dec in ("already_done", "decline"):
        req_finish(cfg, rid, "done" if dec == "already_done" else "declined", reason, by="agent")
        return req_fyi_agent(r, ans, "already done" if dec == "already_done" else "declined")
    installed = []
    if ans["packages"]:
        verdict, names, why = req_check(cfg, dict(r, packages=ans["packages"]))
        if verdict != "install":
            return again(f"the request agent wanted to install {' '.join(ans['packages'])}, but {why}")
        req_update(lambda db: db["requests"][rid].update(state="installing"))
        write_request_views(cfg)
        ok, note = req_install(names, user=r.get("user"))
        if not ok:
            return wait(f"the request agent's install failed: {note}")
        installed = names
    if ans["commands"]:
        ok, ran, why = sbreqagent.run_commands(r.get("user"), ans["commands"], lock=account_lock)
        req_update(lambda db: db["requests"][rid].update(ran=ran))
        sb.log_event("request_agent_ran", r.get("user"), id=rid, ok=ok,
                     commands=" ; ".join(c["cmd"] for c in ran)[:400], **({"why": why[:200]} if why else {}))
        if not ok:
            return again(f"the request agent's change didn't go through ({why}); its plan: {ans['summary']}")
    req_finish(cfg, rid, "done", reason, by="agent", installed=installed or None)
    req_fyi_agent(r, ans, "done")


def req_fyi_agent(r, ans, outcome):
    """A line in the owner account's hourly FYI email: what the request agent decided and did."""
    cmds = "; ".join(ans.get("commands") or [])
    pk = " ".join(ans.get("packages") or [])
    line = f"{outcome}: {ans.get('summary') or req_summary(r)[:120]}" + (f" [ran: {cmds[:200]}]" if cmds else "") \
        + (f" [installed: {pk}]" if pk else "")
    req_update(lambda db: db["fyi"].append({"user": r.get("user"), "agent": True, "outcome": outcome,
                                            "summary": line[:400], "ts": int(time.time())}))


def request_act(cfg, rid, op, by="root", reason=""):
    """The answer to a request: approve (install it) / done / decline."""
    rid = os.path.basename(str(rid or "").strip())
    rid = rid[:-4] if rid.endswith(".txt") else rid
    if op not in ("approve", "done", "decline"):
        raise FriendError("unknown answer; use approve, done or decline")
    r = req_db()["requests"].get(rid) if REQUEST_ID_RE.fullmatch(rid) else None
    if not r:
        raise FriendError(f"no request {sb.printable(rid)[:80]} (see: box friends requests)")
    reopen = (op == "approve" and r.get("kind") == "install" and r.get("state") == "declined"
              and r.get("by") == "auto")  # the owner overrides the rules
    if r.get("state") not in REQ_OPEN and not reopen:
        raise FriendError(f"that request is already {r.get('state')}")
    if op == "approve" and r.get("kind") == "install":
        if r.get("state") == "installing":
            raise FriendError("it's being installed right now")
        req_update(lambda db: db["requests"][rid].update(state="approved", by=by, updated=int(time.time())))
        sb.log_event("request_approved", r.get("user"), id=rid, by=by)
        write_request_views(cfg)
        run(["systemctl", "start", "--no-block", "sharedbox-requests.service"], check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "id": rid, "user": r.get("user"), "state": "approved",
                "message": f"approved: installing {' '.join(r.get('packages') or [])} for {r.get('user')} now; "
                           "their agent is told when it's done"}
    state = "declined" if op == "decline" else "done"
    req_finish(cfg, rid, state, sb.printable(reason)[:200], by=by)
    write_request_views(cfg)
    return {"ok": True, "id": rid, "user": r.get("user"), "state": state,
            "message": f"{'declined' if state == 'declined' else 'closed'} {r.get('user')}'s request; "
                       "their agent will see it"}


def requests_list(include_closed=False):
    recs = sorted(req_db()["requests"].values(), key=lambda r: r.get("ts", 0))
    return [req_public(r) for r in recs if include_closed or r.get("state") in REQ_OPEN]


def cmd_requests(cfg, a):
    if a.done:
        try:
            print(request_act(cfg, a.done, "done", by="root")["message"])
        except FriendError as e:
            die(str(e))
        return
    reqs = requests_list()
    if not reqs:
        print("no open requests")
    for r in reqs:
        print(f"{sb.printable(r['id'])}  [{r['state']}]\n  {fmt_t(r['ts'])}  {r['user']}: "
              f"{sb.printable(req_summary(r))}" + (f"\n  ({r['reason']})" if r.get("reason") else ""))
    if reqs:
        print("\nanswer: box friends requests approve|done|decline ID (as the owner account), "
              "or sharedbox-admin requests --done ID")
