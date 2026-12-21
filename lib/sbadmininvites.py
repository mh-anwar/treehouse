"""Invites: one-time links, and accounts made for an email that Cloudflare then lets in."""

import json
import re
import socket
import subprocess
import sys
import time

import sbcommon as sb
import sbfed
from sbadmincore import account_changes_paused, account_lock, die, gate_delete, gate_mint, run, save_registry
from sbadminpublic import cf_access, cf_mode
from sbadminaccounts import create_user


def cmd_invite(cfg, a):
    """A message to paste to a friend. No terminal anywhere in it. By default the account exists already."""
    pub = sb.public_url(cfg)
    if a.list or a.revoke:
        return invite_admin(a)
    if a.username and a.no_create:
        die("--username needs the account to be created now; drop --no-create")
    if pub and not a.tailscale and not a.no_create:
        try:
            res = invite_account(cfg, a.days, a.note, email=a.email, username=a.username)
        except InviteError as e:
            die(str(e))
        if a.json:
            print(json.dumps(res))
            return
        print(res["message"])
        print(f"\n({res['summary']})", file=sys.stderr)
        return
    if pub and not a.tailscale:
        try:
            text, h, exp = public_invite(cfg, a.days, a.note, email=a.email)
        except InviteError as e:
            die(str(e))
        if a.json:
            link = next((ln.strip() for ln in text.splitlines() if "/i/" in ln), "")
            print(json.dumps({"ok": True, "message": text, "username": None, "link": link, "id": h[:12],
                              "email": (a.email or "").strip().lower() or None, "expires": exp}))
            return
        print(text)
        print(f"\n(invite {h[:12]}, expires {time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))};"
              f" cancel it: sharedbox-admin invite --revoke {h[:12]})", file=sys.stderr)
        return
    text = tailscale_invite(cfg)
    if a.json:
        print(json.dumps({"ok": True, "message": text, "username": None, "link": "", "id": "",
                          "email": None, "expires": None, "note": TAILSCALE_NOTE}))
        return
    print(text)
    if not a.no_create:
        print(f"\n({TAILSCALE_NOTE})", file=sys.stderr)


SUBSCRIPTION_LINE = "You'll need your own Claude Pro/Max, ChatGPT Plus/Pro or Google AI subscription to use the agents."

TAILSCALE_NOTE = ("no account was created: on a Tailscale-only box it needs the friend's Tailscale login, so "
                  "they pick a username on the join page")

# Auto-picked usernames with AUTO_USERNAMES=lotr. Well known first; no villains.
LOTR_NAMES = (
    "frodo", "samwise", "merry", "aragorn", "legolas", "gimli", "boromir", "faramir", "eowyn", "eomer",
    "theoden", "galadriel", "elrond", "arwen", "bilbo", "treebeard", "radagast", "glorfindel", "haldir",
    "celeborn", "bombadil", "goldberry", "beregond", "imrahil", "thranduil", "gloin", "balin", "dwalin",
    "thorin", "bard", "beorn", "rosie", "fili", "kili", "quickbeam", "elladan", "elrohir", "cirdan", "gildor",
    "barliman", "fredegar", "hamfast", "erkenbrand", "gamling", "hama", "elfhelm", "halbarad", "ioreth",
    "bergil", "bombur", "bofur", "bifur", "dori", "nori", "dain", "elendil", "isildur", "earendil", "luthien",
    "beren", "idril", "finrod", "hurin", "ghanburibghan",
)


def username_free(cfg, name, reg):
    """Free for a new account: valid, not a system user/group, not reserved, not in the registry."""
    return not sb.validate_username(name, cfg) and name not in reg.get("users", {})


def _name_base(text):
    s = re.sub(r"[^a-z0-9]", "", (text or "").lower())
    s = re.sub(r"^[^a-z]+", "", s)[:16]
    return s if len(s) >= 3 else ""


def auto_username(cfg, email=None, note=None):
    """A free username for a new friend (AUTO_USERNAMES): never an existing account or system user."""
    reg = sb.registry()
    if (cfg.get("AUTO_USERNAMES") or "email").strip().lower() == "lotr":
        bases = [n for n in LOTR_NAMES if _name_base(n) == n]
    else:
        words = (note or "").split()
        cands = [(email or "").split("@")[0], words[0] if words else "", note or "", "friend"]
        bases = [b for b in map(_name_base, cands) if b][:1]
    for b in bases:
        if username_free(cfg, b, reg):
            return b
    for i in range(2, 10000):  # every base taken: append digits (frodo2, sam2, ...)
        for b in bases:
            cand = b[:16 - len(str(i))] + str(i)
            if username_free(cfg, cand, reg):
                return cand
    raise InviteError("couldn't find a free username; give one with --username")


def invite_account(cfg, days=None, note=None, by=None, email=None, username=None):
    """Create the friend's account now (public front door on) and return what to send them: a dict with
    message, username, link, id, email, expires, summary.

    cloudflare: the account is bound to `email`, which goes on the Access allow list; signing in with it is
    the whole login."""
    if sb.solo(cfg):
        raise InviteError("This machine is set up for one person (solo mode), so it has no friend accounts.")
    if account_changes_paused():
        raise InviteError(account_changes_paused())
    if sbfed.role(cfg) == "secondary":
        raise InviteError("this is a secondary box (BOX_ROLE=secondary): invite on the primary box; "
                          "the account is copied here within minutes")
    pub = sb.public_url(cfg)
    if not pub or not cf_mode(cfg):
        raise InviteError("Public access is disabled; set up Cloudflare, or use a Tailscale invite.")
    days = max(1, min(int(days or sb.cfg_int(cfg, "INVITE_DAYS")), 30))
    note = sb.printable(note or "")[:120]
    email, err = sb.validate_email(email or "")
    if err:
        raise InviteError(err)
    email = (email or "").lower()
    if not email:
        raise InviteError("this machine uses Cloudflare Access: give the friend's email, e.g. "
                          "--email sam@example.com (they log in with it)")
    taken = sb.email_taken(email) if email else None
    if taken:
        raise InviteError(f"{email} already belongs to the account {taken}")
    if email in sb.owner_emails(cfg):
        raise InviteError(f"{email} is the owner's own sign-in: an invite needs the friend's email")
    if username:
        username = username.strip().lower()
        if username in sb.registry().get("users", {}):
            raise InviteError("that username is taken")
        err = sb.validate_username(username, cfg)
        if err:
            raise InviteError(err)
    else:
        username = auto_username(cfg, email, note)
    err = cf_access(cfg, add=[email], quiet=True)
    if err:
        raise InviteError(f"couldn't allow {email} in Cloudflare Access: {err}")
    # an invite is the owner's approval, so JOIN_MODE doesn't apply; MAX_USERS does (inside create_user)
    with account_lock():  # the record is finished in one go: a sign-up or a hand-over package never sees half of it
        rec, err = create_user(cfg, username, "", login="cloudflare", email=email or None)
        if not err:
            reg = sb.registry()
            if username in reg["users"]:  # first visit to / goes to the portal (log in to an AI) instead of T3
                reg["users"][username].update(welcome=True, invited_by=by or "root",
                                              **({"note": note} if note else {}))
                save_registry(reg)
    if err:
        cf_access(cfg, remove=[email], quiet=True)
        raise InviteError(f"couldn't create the account {username}: {err}")
    hello = ("Hey! I've set you up on my coding machine. You get your own AI coding agent (Claude, ChatGPT or Google Antigravity) "
             "that\nbuilds things for you in your browser and keeps running when you close your laptop. "
             "Works on your phone too.\n" + SUBSCRIPTION_LINE)
    sb.log_event("invite_created", by, account=username, email=email, note=note)
    message = f"""{hello}

Open {pub}/ on any device, enter {email}, and type the code Cloudflare emails you. That's it.
The first time, it walks you through logging in to your AI, then "Open T3 in this browser". Your username is {username}.
Stuck? Ask the agent, or text me."""
    return {"ok": True, "message": message, "username": username, "link": f"{pub}/", "id": "",
            "email": email, "expires": None,
            "summary": f"account {username} created for {email} and allowed in Cloudflare Access; "
                       f"undo: box friends remove {username}"}


class InviteError(Exception):
    pass


def public_invite(cfg, days=None, note=None, by=None, email=None):
    """Mint a one-time invite; returns (message to paste, hash, expiry). In cloudflare mode the invite is
    bound to `email`, which is first added to the Access allow list."""
    pub = sb.public_url(cfg)
    if account_changes_paused():
        raise InviteError(account_changes_paused())
    if not pub:
        raise InviteError("Public access is disabled; set up Cloudflare.")
    days = max(1, min(int(days or sb.cfg_int(cfg, "INVITE_DAYS")), 30))
    fields = {}
    email, err = sb.validate_email(email or "")
    if err or not email:
        raise InviteError("this machine uses Cloudflare Access: give the friend's email, e.g. "
                          "--email sam@example.com (they log in with it)")
    email = email.lower()
    taken = sb.email_taken(email)
    if taken:
        raise InviteError(f"{email} already belongs to the account {taken}")
    err = cf_access(cfg, add=[email], quiet=True)
    if err:
        raise InviteError(f"couldn't allow {email} in Cloudflare Access: {err}")
    fields["email"] = email
    with account_lock():  # a hand-over package is built under this lock: an invite is in it, or refused
        if account_changes_paused():
            cf_access(cfg, remove=[email], quiet=True)
            raise InviteError(account_changes_paused())
        tok, h = gate_mint("invites", days * 86400, note=sb.printable(note or "")[:120], by=by or "root", **fields)
    sb.log_event("invite_created", by, invite=h[:12], note=note or "", email=fields.get("email"))
    return (f"""Hey! I've set you up on my coding machine. You get your own AI coding agent (Claude, ChatGPT or Google Antigravity) that
builds things for you in your browser and keeps running when you close your laptop. Works on your phone too.
{SUBSCRIPTION_LINE}

1. Open this link (it works once, for the next {days} days):
   {pub}/i/{tok}
2. It asks for your email: use {email}. You'll get a code by email; type it in.
3. Pick a username, then click through: log in to your AI, then "Open T3 in this browser". That's it.

Later, on any device, just open {pub}/ and sign in with {email} again. Stuck? Ask the agent, or text me.""",
            h, int(time.time()) + days * 86400)


def tailscale_invite(cfg):
    host = socket.gethostname()
    try:
        st = json.loads(run(["tailscale", "status", "--json", "--peers=false"], capture_output=True,
                            text=True, timeout=10).stdout)
        host = (st.get("Self", {}).get("DNSName") or host).rstrip(".") or host
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    url = f"http://{host}:{cfg['WEB_PORT']}/join"
    return f"""Hey! I've set you up on my coding machine. You get your own AI coding agent (Claude, ChatGPT or Google Antigravity) that
builds things for you in your browser and keeps running when you close your laptop.
{SUBSCRIPTION_LINE}

1. Install Tailscale and sign in: https://tailscale.com/download
2. Accept the "shared machine" invite I sent you (check your email), using that same Tailscale account.
3. Open {url}
   Pick a username, then click through: log in to your AI, then "Open T3 in this browser". That's it.

Bookmark {url.replace('/join', '/me')} for later. Stuck? Ask the agent, or text me."""


def invite_admin(a):
    if a.revoke:
        gone = [r for h, r in sb.gate_records("invites") if h.startswith(a.revoke.lower()) and len(a.revoke) >= 6]
        n = gate_delete("invites", lambda h, r: h.startswith(a.revoke.lower()) and len(a.revoke) >= 6)
        print(f"revoked {n} invite(s)")
        cfg = sb.load_config()
        # the email leaves the Access list too, unless it has an account or another open invite
        still = {str(r.get("email") or "").lower() for _, r in sb.gate_records("invites")}
        drop = {str(r.get("email") or "").lower() for r in gone} - still - {""}
        drop = {e for e in drop if not sb.email_taken(e)}
        if drop and not cf_access(cfg, remove=drop):
            print(f"removed from Cloudflare Access: {', '.join(sorted(drop))}")
        return
    rows = sorted(sb.gate_records("invites"),
                  key=lambda x: x[1].get("created", 0))
    if not rows:
        print("no open invites")
    for h, r in rows:
        exp = float(r.get("expires", 0) or 0)
        state = "expired" if exp < time.time() else "expires " + time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
        mail = f"{sb.printable(r['email'])}  " if r.get("email") else ""
        print(f"{h[:12]}  {state:<24} {mail}{sb.printable(r.get('note', ''))}")
