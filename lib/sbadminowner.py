"""The owner account's actions, from `box` and the website: friends, machine settings, updates."""

import json
import os
import pwd
import re
import subprocess
import time

import sbcommon as sb
import sbrunning
from sbadmincore import account_changes_paused, box_portal, gate_delete, run, start_update
from sbadminaccounts import FriendError, access_add, access_list, friend_remove, friend_resume, friend_suspend
from sbadmintelegram import telegram_off, telegram_setup
from sbadminrequests import request_act, requests_list
from sbadminpower import power_action
from sbadminproblems import problems_action
from sbadminsuccessor import successor_action
from sbadminmain import machines_action
from sbadminjoin import joining_action
from sbadminsync import t3_relink

OWNER_FRIEND_ACTIONS = ("friend-suspend", "friend-resume", "friend-remove", "invite-revoke", "hackathon-preview")


def running_stop_any(cfg, by, req):
    """The owner stops something from the All running tab: run `box _portal running-stop KEY` as the account it
    belongs to (that re-derives the key from the live list, so only a real item of theirs can be named). The page
    has already asked; a keep-running server needs force (a second confirmation)."""
    user, key = str(req.get("user") or ""), req.get("key")
    accts = sb.limited_accounts(cfg)
    if user not in accts or not isinstance(key, str) or not sbrunning.KEY_RE.match(key):
        return {"ok": False, "error": "That isn't running any more. Refresh the page."}
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return {"ok": False, "error": "That account is gone."}
    res = box_portal(pw, ["running-stop", key] + (["force"] if req.get("force") else []))
    if res.get("ok"):
        sb.log_event("running_stopped", user, by=by, key=key[:120])
        if user != by:
            res = dict(res, message=f"{user}: {res.get('message') or 'stopped.'}")
    return res


def owner_friend_act(cfg, by, req):
    """The owner dashboard: pause (suspend), resume or remove a friend (removing keeps a tarball of their home
    first), revoke an unused invite link, and list the servers hackathon mode would pause. Answers are finished
    sentences the page shows as they are."""
    action, key = req.get("action"), str(req.get("key") or "")
    try:
        if action == "friend-suspend":
            friend_suspend(cfg, key, by=by)
            return {"ok": True, "message": f"{key} is paused: they can't sign in, and their servers and agents are "
                                           "stopped. Their files are kept. Resume them any time."}
        if action == "friend-resume":
            friend_resume(cfg, key, by=by)
            return {"ok": True, "message": f"{key} can sign in again. Their servers start again when they next "
                                           "use them."}
        if action == "friend-remove":
            res = friend_remove(cfg, key, archive=True, by=by)
            return {"ok": True, "message": f"{key}'s account is removed." + (
                " A copy of their files is kept on this machine; your agent can find it for you."
                if res.get("archive") else "")}
    except FriendError as e:
        return {"ok": False, "error": str(e)}
    if action == "invite-revoke":
        if account_changes_paused():  # the new main machine took a copy of the open invites
            return {"ok": False, "error": account_changes_paused()}
        if not re.fullmatch(r"[0-9a-f]{12,128}", key):
            return {"ok": False, "error": "That invite isn't there any more. Refresh the page."}
        n = gate_delete("invites", lambda h, r: h == key)
        sb.log_event("invite_revoked", by)
        return ({"ok": True, "message": "Invite cancelled. Its link no longer works."} if n else
                {"ok": False, "error": "That invite isn't there any more. Refresh the page."})
    if action == "hackathon-preview":
        return {"ok": True, "servers": sb.hackathon_candidates(cfg)}
    return {"ok": False, "error": "unknown action"}


FRIENDS_ACTIONS = ("friends-list", "friends-remove", "friends-suspend", "friends-resume", "friends-email",
                   "friends-access", "friends-requests", "friends-request", "friends-issues",
                   "friends-update", "tune-service", "hackathon", "reboot-hold", "friends-boxes", "telegram-setup",
                   "friends-invites", "friends-invite-cancel", "friends-relink", "power", "backup", "machines",
                   "maintenance", "janitor", "problems", "successor")


def last_active_map(days=7, floor=0.05):
    """name -> ts of the newest health sample where that account used at least `floor` cores."""
    path = os.path.join(sb.STATE_DIR, "health", "metrics.jsonl")
    cutoff, out, prev = time.time() - days * 86400, {}, {}
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - (24 << 20)))  # 7 days of minute samples
            data = f.read().decode(errors="replace")
    except OSError:
        return out
    for line in data.splitlines():
        try:
            r = json.loads(line)
            ts = float(r["ts"])
            users = r.get("users") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if ts < cutoff or not isinstance(users, dict):
            continue
        for name, u in users.items():
            if not (isinstance(u, list) and len(u) >= 2 and isinstance(u[0], (int, float))):
                continue
            p = prev.get(name)
            if p and 0 < ts - p[0] <= 3600 and u[0] >= p[1] and (u[0] - p[1]) / 1e6 / (ts - p[0]) >= floor:
                out[name] = ts
            prev[name] = (ts, u[0])
    return out


def friends_list(cfg):
    users = sb.friend_users()
    usage = (sb.read_json(sb.USAGE, {}) or {}).get("users") or {}
    seen = last_active_map()
    rows = []
    for name, r in sorted(users.items()):
        u = usage.get(name) or {}
        rows.append({"username": name, "email": r.get("email"), "status": r.get("status", "active"),
                     "joined": r.get("created"), "disk": u.get("disk"), "disk_budget": u.get("budget"),
                     "disk_stale": bool(u.get("disk_stale")), "disk_measured": u.get("disk_measured"),
                     "over_budget": None if u.get("disk_stale") or u.get("disk") is None else bool(u.get("over")),
                     "last_active": seen.get(name),
                     "login": r.get("login"), "invited_by": r.get("invited_by"), "note": r.get("note")})
    return {"ok": True, "friends": rows, "open_requests": len(requests_list()),
            "max_users": sb.cfg_int(cfg, "MAX_USERS"), "join_mode": cfg.get("JOIN_MODE")}


def issues_summary(days=7, user=None):
    days = max(1, min(int(days or 7), 90))
    rows = sb.read_issues(time.time() - days * 86400, users=[user] if user else None)
    groups = [{"count": n, "users": users, "first": first, "last": last, "kind": r["kind"], "auto": bool(r.get("auto")),
               "text": sb.printable(r["text"])[:500], "agent": sb.printable(r.get("agent", "?")),
               "cwd": sb.printable(r.get("cwd", ""))}
              for n, users, first, last, r in sb.group_issues(rows)]
    return {"ok": True, "days": days, "total": len(rows), "users": len({r["user"] for r in rows}),
            "groups": groups, "raw": rows}


def friends_action(cfg, by, req):
    """One `box friends` request from an ADMIN_USERS account (the drop file's owner, checked by the caller)."""
    act, name = req.get("action"), str(req.get("name") or "")[:64]
    try:
        if act == "friends-list":
            return friends_list(cfg)
        if act == "friends-update":
            return start_update(cfg, by)
        if act == "friends-remove":
            return friend_remove(cfg, name, bool(req.get("archive")), by=by)
        if act == "friends-suspend":
            return friend_suspend(cfg, name, by=by)
        if act == "friends-resume":
            return friend_resume(cfg, name, by=by)
        if act == "friends-email":
            return access_add(cfg, str(req.get("email") or "")[:300], name, by=by)
        if act == "friends-access":
            return access_list(cfg)
        if act == "friends-invites":  # unused invite links (id = the start of the record's hash)
            now = time.time()
            return {"ok": True, "invites": [{"id": h[:16], "email": r.get("email") or "", "expires": r.get("expires")}
                                            for h, r in sb.gate_records("invites") if float(r.get("expires") or 0) > now]}
        if act == "friends-invite-cancel":
            if account_changes_paused():  # the new main machine took a copy of the open invites
                return {"ok": False, "error": account_changes_paused()}
            pre = str(req.get("id") or "").lower()
            if not re.fullmatch(r"[0-9a-f]{12,128}", pre):
                return {"ok": False, "error": "that isn't an invite id (see: box friends invites)"}
            n = gate_delete("invites", lambda h, r: h.startswith(pre))
            if n:
                sb.log_event("invite_revoked", by)
            return ({"ok": True, "message": "Invite cancelled. Its link no longer works."} if n else
                    {"ok": False, "error": "no open invite with that id (see: box friends invites)"})
        if act == "friends-requests":
            return {"ok": True, "requests": requests_list(bool(req.get("all")))}
        if act == "friends-request":
            return request_act(cfg, str(req.get("id") or "")[:200], str(req.get("op") or ""), by=by,
                               reason=str(req.get("reason") or "")[:200])
        if act == "friends-issues":
            res = issues_summary(req.get("days") if isinstance(req.get("days"), int) else 7)
            res.pop("raw")
            return res
        if act == "hackathon":
            return hackathon_set(cfg, req, by)
        if act == "janitor":  # `box janitor act on|off`
            return janitor_set(cfg, req, by)
        if act == "problems":  # `box problems on|off|ask`
            return problems_action(cfg, by, req)
        if act == "successor":  # `box successor [on|watch|off|prefer|exclude|allow|witness|test|take]`
            return successor_action(cfg, req, by)
        if act == "reboot-hold":
            return reboot_hold_set(cfg, req, by)
        if act == "friends-boxes":
            return boxes_set(str(req.get("boxes") or "")[:2000], by)
        if act == "friends-relink":
            return t3_relink(cfg, name, str(req.get("box") or "")[:64], by)
        if act == "power":  # `box power|wake|shutdown`
            return power_action(cfg, by, req)
        if act == "backup":  # `box backup`: backups to another machine, or keeping other machines' backups here
            return backup_action(req, by)
        if act == "machines":  # `box machines [main NAME]`
            res = joining_action(cfg, by, req)
            return machines_action(cfg, by, req) if res is None else res
        if act == "maintenance":  # `box maintenance [on|off]`
            return maintenance_action(req, by)
        if act == "tune-service":
            return tune_service(str(req.get("op") or ""), str(req.get("unit") or "")[:80], by=by)
        if act == "telegram-setup":  # `box telegram setup|off`: the Settings tab's Telegram bot
            if req.get("op") == "off":
                telegram_off(cfg, by=by)
                return {"ok": True, "message": "Telegram is off. Everyone's phone connections are kept and work again when it's back on."}
            return telegram_setup(cfg, req.get("token"), by=by)
    except FriendError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unknown request"}


def boxes_set(value, by):
    """`box friends boxes "a=100.x b=100.y"`: write BOXES. Every entry must be valid (a typo must not silently
    drop a box). sharedbox-web re-reads it within 30 s, no restart."""
    items = [x for x in re.split(r"[\s,]+", value) if x]
    parsed = sb.boxes({"BOXES": " ".join(items)})
    if len(parsed) != len(items):
        bad = [x for x in items if f"{x.partition('=')[0].lower()}={x.partition('=')[2]}" not in
               {f"{n}={ip}" for n, ip in parsed.items()}]
        return {"ok": False, "error": "each machine must be NAME=TAILSCALE-IP (lowercase name, a 100.x address, no "
                                      f"repeats); not valid: {' '.join(bad)[:300]}"}
    line = " ".join(f"{n}={ip}" for n, ip in parsed.items())
    sb.set_config({"BOXES": line})
    sb.log_event("boxes_set", by, boxes=line)
    return {"ok": True, "boxes": parsed,
            "message": f"BOXES={line}. The dashboard shows them within a minute. Put the same line on every machine. "
                       "(box machines add NAME links a new machine by itself, everywhere.)"
            if line else "BOXES cleared: the dashboard no longer shows other machines."}


def janitor_set(cfg, req, by):
    """`box janitor act on|off` / the Settings tab's Cleanup card: JANITOR_MODE=act (stop what has proof it's a
    leftover, after its waiting time) or report (only show it). The next sweep (within 2 minutes) uses it."""
    op = str(req.get("op") or "")
    if op not in ("act", "report"):
        return {"ok": False, "error": "Choose whether the cleanup may stop leftovers or only report them."}
    sb.set_config({"JANITOR_MODE": op})
    sb.log_event("janitor_mode", by, mode="stop leftovers by itself" if op == "act" else "only report")
    return {"ok": True, "mode": op, "message": (
        "Cleanup now stops what finished agent sessions left behind, after its waiting time. Terminals, editors, "
        "databases and anything busy are still only shown." if op == "act" else
        "Cleanup only reports now: nothing is stopped by itself.")}


HACKATHON_MAX_DAYS = 7


def hackathon_set(cfg, req, by):
    """`box hackathon on|off` from an admin: write HACKATHON_UNTIL/USERS and apply the change right away."""
    op = str(req.get("op") or "")
    if op == "off":
        sb.set_config({"HACKATHON_UNTIL": ""})
    elif op == "on":
        until = str(req.get("until") or "").strip()
        ts = sb.parse_local_time(until)
        if not ts or ts <= time.time():
            return {"ok": False, "error": f"--until must be a future local time like 2026-11-15 00:00 (got {until!r})"}
        if ts - time.time() > HACKATHON_MAX_DAYS * 86400:
            return {"ok": False, "error": f"at most {HACKATHON_MAX_DAYS} days ahead"}
        known = set(sb.friend_users()) | set(sb.admin_users(cfg))
        users = [u for u in re.split(r"[\s,]+", str(req.get("users") or "")) if u]
        bad = [u for u in users if u not in known]
        if bad:
            return {"ok": False, "error": f"no such account here: {' '.join(bad)}"}
        sb.set_config({"HACKATHON_UNTIL": until, "HACKATHON_USERS": " ".join(dict.fromkeys(users))})
    else:
        return {"ok": False, "error": "op must be on or off"}
    new = sb.load_config()
    sb.hackathon_reconcile(new)
    sb.log_event("hackathon_set", by, op=op, until=new.get("HACKATHON_UNTIL", ""),
                 users=new.get("HACKATHON_USERS", ""))
    return {"ok": True, "active": new.get("HACKATHON") == "1", "until": new.get("HACKATHON_UNTIL", ""),
            "users": new.get("REQUEST_OPEN_USERS", "") if new.get("HACKATHON") == "1" else ""}


REBOOT_HOLD_MAX_DAYS = 7


def maintenance_action(req, by):
    """`box maintenance [on [--hours N] [--why W] | off]`: this machine's planned-maintenance mark (the same as
    `sharedbox-recovery maintenance`, the entry point other tooling calls)."""
    op = req.get("op") if req.get("op") in ("on", "off") else "status"
    cmd = [os.path.join(sb.LIB_DIR, "sharedbox-recovery"), "maintenance", op, "--json", "--by", str(by)[:32]]
    machine = str(req.get("machine") or "").strip().lower()
    if machine:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", machine):
            return {"ok": False, "error": "--machine must be one of the linked machines' names"}
        cmd.append("--machine=" + machine)
    if op == "on":
        try:
            hours = float(req.get("hours") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "--hours must be a number"}
        if hours < 0 or hours > 14 * 24:
            return {"ok": False, "error": "--hours must be between 0 and 336 (14 days)"}
        cmd += ["--hours", str(hours), "--why=" + sb.printable(str(req.get("why") or ""))[:200]]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        got = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"that didn't work: {type(e).__name__}"}
    if op != "status":
        sb.log_event("maintenance", by, op=op, machine=machine or "this machine")
    return got if isinstance(got, dict) else {"ok": False, "error": "that didn't work"}


def reboot_hold_set(cfg, req, by):
    """`box reboot hold|off` from an admin: write REBOOT_HOLD_UNTIL and apply the override right away."""
    op = str(req.get("op") or "")
    if op == "off":
        sb.set_config({"REBOOT_HOLD_UNTIL": ""})
    elif op == "on":
        until = str(req.get("until") or "").strip()
        ts = sb.parse_local_time(until)
        if not ts or ts <= time.time():
            return {"ok": False, "error": f"--until must be a future local time like 2026-11-22 12:00 (got {until!r})"}
        if ts - time.time() > REBOOT_HOLD_MAX_DAYS * 86400:
            return {"ok": False, "error": f"at most {REBOOT_HOLD_MAX_DAYS} days ahead"}
        sb.set_config({"REBOOT_HOLD_UNTIL": until})
    else:
        return {"ok": False, "error": "op must be on or off"}
    new = sb.load_config()
    sb.reboot_hold_reconcile(new)
    cancelled = False
    if op == "on" and sb.pending_shutdown():
        r = run(["/sbin/shutdown", "-c"], check=False, capture_output=True, text=True)
        cancelled = r.returncode == 0
    run(["systemctl", "start", "--no-block", "sharedbox-tick.service"], check=False, capture_output=True)
    sb.log_event("reboot_hold_set", by, op=op, until=new.get("REBOOT_HOLD_UNTIL", ""), cancelled=cancelled)
    rb = sb.reboot_info(new)
    return {"ok": True, "active": bool(sb.reboot_hold_until(new)), "until": new.get("REBOOT_HOLD_UNTIL", ""),
            "cancelled": cancelled, "next_reboot": rb.get("at")}


TUNE_STATE = os.path.join(sb.STATE_DIR, "tune.json")


def backup_module():
    """lib/sharedbox-backup, a program without .py, loaded as a module."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("sbbackup", os.path.join(sb.LIB_DIR, "sharedbox-backup"))
    bk = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbbackup", loader))
    loader.exec_module(bk)
    return bk


def backup_action(req, by):
    """`box backup ...` from an admin: lib/sharedbox-backup does the work (its answer may carry a backup key, a
    secret: the reply file is readable by the admin who asked only)."""
    return backup_module().admin(req, by)


def backup_peer(cfg, me, frm, args, by):
    """Root on another machine about its backups (lib/sbbackupauto.py; the request's signature is already checked)."""
    import sbbackupauto
    return sbbackupauto.answer_peer(backup_module().this(), cfg, me, frm, args, by)


def backup_password(by):
    """The owner dashboard: the password of this machine's own backup drive, to keep somewhere else."""
    import sbbackupauto
    try:
        return {"ok": True, "secret": sbbackupauto.show_pass(backup_module().this(), by)}
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e)}


def tune_service(op, unit, by):
    """`box tune disable|enable NAME` (owner only, after the owner said yes): a service from sharedbox-tune's
    fixed list of ones a server rarely needs. Never anything else; reversible with enable; logged."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("sbtune", os.path.join(sb.LIB_DIR, "sharedbox-tune"))
    tune = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbtune", loader))
    loader.exec_module(tune)
    unit = unit if unit.endswith(".service") else unit + ".service"
    if op not in ("disable", "enable"):
        raise FriendError("use: box tune disable NAME  or  box tune enable NAME")
    if unit not in tune.SWITCHABLE:
        raise FriendError(f"{sb.printable(unit)[:60]} isn't on the list treehouse may switch "
                          f"({', '.join(sorted(u.removesuffix('.service') for u in tune.SWITCHABLE))})")
    if op == "disable" and unit == "wpa_supplicant.service" and tune.wireless_in_use():
        raise FriendError("a Wi-Fi link is up: the machine may be using wpa_supplicant for its network, so it stays on")
    r = run(["systemctl", f"{op}", "--now", unit], check=False, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise FriendError(f"systemctl {op} {unit} failed: {(r.stderr or '').strip()[-300:]}")
    st = sb.read_json(TUNE_STATE, {}) or {}
    st.setdefault("services", {})[unit] = {"state": op + "d", "by": by, "ts": int(time.time())}
    sb.write_json(TUNE_STATE, st, mode=0o644)
    sb.log_event("tune_service", by, unit=unit, op=op)
    return {"ok": True, "message": f"{unit.removesuffix('.service')} {op}d"
            + (" (turn it back on any time: box tune enable " + unit.removesuffix(".service") + ")"
               if op == "disable" else "")}
