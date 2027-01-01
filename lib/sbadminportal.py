"""The website's buttons for one account (root checks who asks, then runs `box _portal` as them)."""

import glob
import json
import os
import pwd
import re
import subprocess
import time
import urllib.request

import sbcommon as sb
import sbconnect
import sbrunning
from sbadmincore import (
    account_lock, as_user, box_portal, owner_t3_user, running_all, save_registry, start_update, t3_https)
from sbadminpublic import cf_email, cf_mode
from sbadminaccounts import handle_boost
from sbadmininvites import InviteError, invite_account
from sbadmintelegram import handle_telegram, telegram_off, telegram_setup
from sbadminpower import power_action
from sbadminjoin import joining_action
from sbadminowner import (
    OWNER_FRIEND_ACTIONS, backup_password, hackathon_set, janitor_set, owner_friend_act, running_stop_any)

PORTAL_KEYS = ("claude", "codex", "gh", "t3connect", "antigravity")


def handle_owner_pair(cfg, rid, req):
    """The owner opened the public site in a new browser: mint a one-time pairing token for their own T3
    (OWNER_SITE_T3, else OWNER_T3_PORT), so they go straight in instead of seeing T3's "paste a pairing token" screen."""
    email = cf_email(cfg, req.get("cf_jwt")) if cf_mode(cfg) else None
    if not email or email not in sb.owner_emails(cfg) or not cfg.get("OWNER_T3_PORT", "").strip().isdigit():
        return {"ok": False, "error": "not the owner"}
    pw = owner_t3_user(cfg)
    if not pw:
        return {"ok": False, "error": "OWNER_T3_USER doesn't exist"}
    # T3 may be asleep (`box _t3-tick`): a request to its port wakes it (sb-t3.socket); `t3 pair` needs it running
    host = cfg.get("GATE_BACKEND_HOST") or "tailscale"
    host = sb.tailscale_ip4() if host == "tailscale" else host
    port, home = sb.owner_site_t3(cfg)
    if home and (os.path.realpath(home) != home or not os.path.isdir(home) or os.stat(home).st_uid != pw.pw_uid):
        return {"ok": False, "error": "OWNER_SITE_T3 doesn't name a folder of the owner account"}
    deadline = time.time() + 45
    while host and time.time() < deadline:
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    f"http://{host}:{port}/api/auth/session", timeout=10):
                break
        except urllib.error.HTTPError:
            break  # it answered
        except (OSError, ValueError):
            time.sleep(1)
    # the owner T3 runtime (newest), else the system one
    bins = sorted(glob.glob(os.path.join(home or pw.pw_dir, ".t3/runtime/versions/*/t3")), key=os.path.getmtime)
    t3 = bins[-1] if bins else "/usr/local/bin/t3"
    try:
        r = as_user(pw, [t3, "pair", "--ttl", "10m", "--label", "owner (treehouse)"]
                    + (["--base-dir", os.path.join(home, ".t3")] if home else []), timeout=60)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "pairing took too long"}
    m = re.search(r"Pairing URL:\s*(\S+)", r.stdout or "")
    if not m:
        return {"ok": False, "error": "pairing failed: " + (r.stderr or r.stdout or "")[-200:]}
    sb.log_event("owner_paired", pw.pw_name)
    return {"ok": True, "pair_url": m.group(1)}


# what the owner /_box/me page may do as the owner account: the dashboard's server controls, and the same
# AI / GitHub logins friends get (login, code, check, peer-login, peer-check: checked below exactly as for a friend).
# Their SSH keys and T3 Code are their own business, set up on the box itself.
OWNER_PORTAL_ACTIONS = ("status", "serve-ls", "shared-ls", "serve-ctl", "serve-logs", "shared-ctl", "serve-set",
                        "shared-logs", "self-update", "invite", "boost", "running-stop",
                        "running-all", "running-stop-any", "telegram", "telegram-setup",
                        "msg", "where", "restore", "projects")
OWNER_PORTAL_ACTIONS += ("hackathon",)  # the dashboard's Settings tab: same as `box hackathon on|off`
OWNER_PORTAL_ACTIONS += ("janitor",)  # the Settings tab's Cleanup card: same as `box janitor act on|off`
OWNER_PORTAL_ACTIONS += ("janitor-item",)  # the Servers tab's Cleanup card: Keep / Stop (box janitor keep|stop ID)
OWNER_PORTAL_ACTIONS += ("login", "code", "check", "peer-login", "peer-check")  # the owner Account tab logins
# the Account tab's per-machine AI accounts: sign in / sign out on one machine, and the code for a sign-in there
OWNER_PORTAL_ACTIONS += ("peer-code", "logout", "peer-logout", "account-share")
OWNER_PORTAL_ACTIONS += ("skills-repo",)  # the Account tab's "Your skills" (box skills repo)
# the buttons that finish a job on its own tab: server descriptions, "still need it?", "keep this project", problem
# reports on/off (as the owner account, like a friend), and the Friends tab's pause/resume/remove/revoke
OWNER_PORTAL_ACTIONS += ("serve-describe", "shared-describe", "running-ok", "project-keep", "issues")

OWNER_PORTAL_ACTIONS += OWNER_FRIEND_ACTIONS
OWNER_PORTAL_ACTIONS += ("history",)  # the History tab: the owner account's old chats (box me chats|prompts|show)
OWNER_PORTAL_ACTIONS += ("team-work",)  # Home's Team work card (box team board)
OWNER_PORTAL_ACTIONS += ("power",)  # the Machines tab's Turn on / Turn off (lib/sbpower.py)
OWNER_PORTAL_ACTIONS += ("backup-password",)  # Home's "Needs you": the backup drive's password (lib/sbbackupauto.py)
OWNER_PORTAL_ACTIONS += ("machines",)  # the Machines tab's Add a machine, Cancel and Remove (lib/sbadminjoin.py)
ACCOUNT_KEYS = ("claude", "codex", "antigravity")  # logins each machine can have its own account for


def handle_team(name, pw, req):
    """Teammates' agents in this account's T3. Each half runs as its own account (`box _portal team`): the T3's
    owner mints a one-time pairing link labelled for the teammate, the teammate's T3 links it at the access
    level the owner picked. Revoking ends the session on this side and forgets the link on the other."""
    op = req.get("op")
    mates = sorted(n for n, r in sb.friend_users().items() if n != name and r.get("status", "active") == "active")
    if op == "list":
        res = box_portal(pw, ["team"], input_text=json.dumps({"op": "list"}))
        return dict(res, people=mates, access=dict(sbconnect.TEAM_ACCESS)) if res.get("ok") else res
    to = req.get("to")
    if to not in mates:
        return {"ok": False, "error": "pick a teammate"}
    to_pw = pwd.getpwnam(to)
    if op == "grant":
        access = req.get("access")
        if access not in sbconnect.TEAM_ACCESS:
            return {"ok": False, "error": "pick what their agents may do"}
        res = box_portal(pw, ["team"], input_text=json.dumps({"op": "grant", "to": to}))
        if not res.get("ok"):
            return res
        got = box_portal(to_pw, ["team"], input_text=json.dumps({"op": "accept", "pair_url": res["pair_url"],
                                                                  "access": access}))
        if not got.get("ok"):
            box_portal(pw, ["team"], input_text=json.dumps({"op": "revoke", "to": to}))
            return {"ok": False, "error": f"couldn't link it in {to}'s T3: {got.get('error') or 'no answer'}"}
        sb.log_event("team_link", name, to=to, access=access)
        return {"ok": True, "message": f"{to}'s agents can now work in your T3 "
                                       f"({sbconnect.TEAM_ACCESS[access].lower()}). Stop it here any time."}
    if op == "revoke":
        res = box_portal(pw, ["team"], input_text=json.dumps({"op": "revoke", "to": to}))
        if res.get("ok") and res.get("origin"):
            box_portal(to_pw, ["team"], input_text=json.dumps({"op": "forget", "origin": res["origin"]}))
        sb.log_event("team_unlink", name, to=to)
        return {"ok": True, "message": f"{to}'s agents can't work in your T3 any more."} if res.get("ok") else res
    return {"ok": False, "error": "unknown action"}


def handle_portal(cfg, rid, req):
    owner = False
    if req.get("cf_jwt") is not None:  # cloudflare mode: identity = the Access token's email, verified here
        email = cf_email(cfg, req.get("cf_jwt")) if cf_mode(cfg) else None
        name, _ = sb.user_by_email(email) if email else (None, None)
        if not name and email and email in sb.owner_emails(cfg) and not sb.email_taken(email):
            pw = owner_t3_user(cfg)  # CF_OWNER_EMAILS act as the owner account (never a friend's)
            if not pw:
                return {"ok": False, "error": "OWNER_T3_USER doesn't exist"}
            name, owner = pw.pw_name, True
        if not name:
            return {"ok": False, "relogin": True, "error": "your Cloudflare login couldn't be verified; reload"}
    else:
        ip = str(req.get("ip", ""))
        who = sb.person_whois(cfg, ip) if ip else None
        # re-verify identity ourselves rather than trusting the web process
        if not who or who["id"] != str(req.get("ts_id")) or ip == sb.tailscale_ip4():
            return {"ok": False, "error": "could not verify your Tailscale identity"}
        name = next((n for n, r in sb.friend_users().items() if r.get("ts_id") == who["id"]), None)
        if not name:
            return {"ok": False, "error": "no account for this Tailscale login yet"}
    if owner:
        if req.get("action") not in OWNER_PORTAL_ACTIONS:
            return {"ok": False, "error": "not available for the owner account"}
        if req.get("action") == "boost":
            return handle_boost(cfg, name, req)
        if req.get("action") == "telegram":
            return handle_telegram(cfg, name, req)
        if req.get("action") == "telegram-setup":  # the owner Settings tab: paste the @BotFather token, or off
            if req.get("op") == "off":
                telegram_off(cfg, by=name)
                return {"ok": True, "message": "Telegram is off. Everyone's phone connections are kept and work again when it's back on."}
            return telegram_setup(cfg, req.get("token"), by=name)
        if req.get("action") == "self-update":
            return start_update(cfg, name)
        if req.get("action") == "backup-password":
            return backup_password(name)
        if req.get("action") == "running-all":
            return running_all(cfg)
        if req.get("action") == "running-stop-any":  # All running's Stop: anyone's item, as that account
            return running_stop_any(cfg, name, req)
        if req.get("action") == "hackathon":  # {"op": "on"|"off", "until": "YYYY-MM-DD HH:MM", "users": "a b"}
            return hackathon_set(cfg, {k: req.get(k) for k in ("op", "until", "users")}, name)
        if req.get("action") == "janitor":  # {"op": "act"|"report"}: the cleanup may stop leftovers, or only report
            return janitor_set(cfg, req, name)
        if req.get("action") == "invite":  # the owner dashboard: same as `box invite --email ... --note ...`
            try:
                res = invite_account(cfg, None, str(req.get("note") or "")[:120], by=name,
                                     email=str(req.get("email") or "")[:300] or None)
            except InviteError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "invite_message": res.get("message", ""), "invite_user": res.get("username") or "",
                    "invite_link": res.get("link", ""), "invite_email": res.get("email", "")}
        if req.get("action") == "power":  # the Machines tab's Turn on / Turn off
            return power_action(cfg, name, req)
        if req.get("action") == "machines":  # not `join`, `follow` or moving the main role: those are commands
            return (joining_action(cfg, name, req) if req.get("op") in ("add", "cancel", "remove-ask", "remove", "joining") else
                    {"ok": False, "error": "unknown action"})
        if req.get("action") in OWNER_FRIEND_ACTIONS:  # the Friends and Settings tabs' buttons
            return owner_friend_act(cfg, name, req)
        rec = {}
    else:
        rec = sb.friend_users()[name]
    if rec.get("status", "active") != "active":
        return {"ok": False, "error": "your account is suspended; ask the owner"}
    if rec.get("welcome"):  # made at invite time: the gate stops sending / to the portal now it's been seen
        with account_lock():
            reg = sb.registry()
            if (reg["users"].get(name) or {}).pop("welcome", None):
                save_registry(reg)
    pw = pwd.getpwnam(name)
    action, key = req.get("action"), req.get("key")
    if action == "boost":
        return handle_boost(cfg, name, req)
    if action == "telegram":
        return handle_telegram(cfg, name, req)
    if action == "restore":  # an archived project back in ~ (box restore NAME, as this account)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._/ -]{0,120}", key) or ".." in key:
            return {"ok": False, "error": "no such project"}
        return box_portal(pw, ["restore", key])
    if action == "projects":  # "Projects on all your machines": on/off for one repo in ~ (box projects, as this account)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", key) \
                or req.get("op") not in ("on", "off"):
            return {"ok": False, "error": "no such project"}
        return box_portal(pw, ["projects", key, req["op"]])
    if action in ("msg", "where"):  # the dashboard's inbox and "where is everyone", run as this account
        fields = ("op", "id", "text", "to", "title", "context", "level", "due", "status", "until", "clear", "private")
        payload = {k: req[k] for k in fields if k in req and isinstance(req[k], (str, bool, int))}
        return box_portal(pw, [action], input_text=json.dumps(payload))
    if action == "history":  # their own old chats, read as them from their ~/me (box me chats|prompts|show)
        payload = {k: req[k] for k in ("op", "id", "q", "when", "project", "all", "page", "at")
                   if k in req and isinstance(req[k], (str, bool, int))}
        return box_portal(pw, [action], input_text=json.dumps(payload))
    if action == "skills-repo":  # the person's GitHub skills repo on every machine, or off (box skills repo)
        import sbskillsrepo
        if not isinstance(key, str) or not (key == "off" or sbskillsrepo.parse_repo(key) == key):
            return {"ok": False, "error": "That isn't a GitHub repo."}
        return box_portal(pw, ["skills-repo", key])
    if action == "account-share":  # one machine's subscription for one provider (box login KEY --share-with)
        box, choice = req.get("box"), req.get("choice")
        if key not in ACCOUNT_KEYS or not isinstance(choice, str) \
                or not (choice in ("all", "none") or sb.BOX_NAME_RE.fullmatch(choice)) \
                or box is not None and not (isinstance(box, str) and sb.BOX_NAME_RE.fullmatch(box)):
            return {"ok": False, "error": "unknown machine"}
        return box_portal(pw, ["account-share", key, f"{choice}:{box or ''}"])
    if action in ("peer-login", "peer-check", "peer-code", "peer-logout", "logout"):
        # another of this person's machines (all of them, or `box`: one), or signing out here. `box _portal` checks
        # the machine against its own list of connected machines again.
        box = req.get("box")
        box = box if isinstance(box, str) and sb.BOX_NAME_RE.fullmatch(box) else None
        if action == "logout":
            return box_portal(pw, ["logout", key]) if key in ACCOUNT_KEYS else {"ok": False, "error": "unknown login"}
        one_box = action in ("peer-code", "peer-logout")  # these always name the machine
        if (key not in ACCOUNT_KEYS if one_box else key not in ("t3connect",) + ACCOUNT_KEYS) \
                or (one_box or key not in ("t3connect", "codex")) and not box:
            return {"ok": False, "error": "unknown login"}
        if action == "peer-code":
            return box_portal(pw, [action, key, box], input_text=str(req.get("code", ""))[:1000])
        return box_portal(pw, [action, key] + ([box] if box else []))
    if action == "team":  # the dashboard's "Let a teammate's agents work in your T3"
        return handle_team(name, pw, req)
    if action == "status":
        return box_portal(pw, ["status"])
    if action in ("t3", "t3app", "t3app-all"):
        t3_https()  # pairing links use the https address once it is served
    if action == "t3":
        return box_portal(pw, ["t3-pair"])
    if action == "t3app":  # the same pairing, labelled for the T3 app on their laptop (the dashboard's setup prompt)
        return box_portal(pw, ["t3-pair", "app"])
    if action == "t3app-all":  # the same, from every machine their account is on (the all-machines setup prompt)
        return box_portal(pw, ["t3-pair-all"])
    if action == "add-key":
        key, err = sb.validate_pubkey(str(req.get("sshkey", "")))
        return {"ok": False, "error": err} if err else box_portal(pw, ["add-key"], input_text=key + "\n")
    if action in ("serve-ls", "shared-ls", "team-work"):
        return box_portal(pw, [action])
    if action == "running-stop":  # `box _portal` matches the key against this account's live list again
        if not isinstance(key, str) or not sbrunning.KEY_RE.match(key):
            return {"ok": False, "error": "That isn't running any more. Refresh the page."}
        return box_portal(pw, ["running-stop", key] + (["force"] if req.get("force") else []))
    if action in ("serve-describe", "shared-describe"):  # "Add a description" on a server card
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", key) or key == "t3":
            return {"ok": False, "error": "no such server"}
        about = " ".join(str(req.get("about") or "").split())[:300]
        if action == "shared-describe":
            return box_portal(pw, [action, key], input_text=about)
        imp = req.get("importance") if req.get("importance") in ("important", "safe-to-stop") else ""
        return box_portal(pw, [action, key], input_text=json.dumps({"about": about, "importance": imp}))
    if action == "janitor-item":  # the Cleanup card's Keep / Stop: `box janitor keep|stop ID`, as the account
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{8}", key) or req.get("op") not in ("keep", "stop"):
            return {"ok": False, "error": "That isn't there any more. Refresh the page."}
        return box_portal(pw, ["janitor-item", key, req["op"]])
    if action == "running-ok":  # "Still need it?" -> Keep it
        if not isinstance(key, str) or not sbrunning.KEY_RE.match(key):
            return {"ok": False, "error": "That isn't running any more. Refresh the page."}
        return box_portal(pw, ["running-ok", key])
    if action == "project-keep":  # "Soon moved to the archive" -> Keep it
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", key):
            return {"ok": False, "error": "no such project"}
        return box_portal(pw, ["project-keep", key])
    if action == "issues":  # problem reports on or off for this account
        if req.get("op") not in ("on", "off"):
            return {"ok": False, "error": "unknown action"}
        return box_portal(pw, ["issues", req["op"]])
    if action == "serve-set":  # a server's switches on the dashboard (box serve keep / box serve hackathon)
        what, val = req.get("what"), req.get("value")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", key) or key == "t3" \
                or (what, val) not in (("keep", "on"), ("keep", "off"), ("hackathon", "pause"), ("hackathon", "keep")):
            return {"ok": False, "error": "no such server"}
        return box_portal(pw, ["serve-set", key, f"{what}:{val}"])
    if action in ("serve-ctl", "serve-logs", "shared-ctl", "shared-logs"):
        # `box _portal` checks again (and only touches sb-* units the friend made); never pass a leading "-"
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", key) \
                or (action.startswith("serve-") and key == "t3"):
            return {"ok": False, "error": "no such server"}
        if action.endswith("-logs"):
            return box_portal(pw, [action, key])
        op = req.get("op")
        if op not in ("start", "stop", "restart") + (("rm",) if action == "serve-ctl" else ()):
            return {"ok": False, "error": "unknown action"}
        return box_portal(pw, [action, key, op])
    if key not in PORTAL_KEYS:
        return {"ok": False, "error": "unknown login"}
    if action == "login":
        return box_portal(pw, ["login-start", key] + (["console"] if req.get("console") else []))
    if action == "code":
        return box_portal(pw, ["login-code", key], input_text=str(req.get("code", ""))[:1000])
    if action == "check":
        return box_portal(pw, ["login-check", key])
    return {"ok": False, "error": "unknown action"}
