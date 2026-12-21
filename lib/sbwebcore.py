"""What every part of the website shares (lib/sharedbox-web): the config, this machine's own names and addresses, form
tokens, and the calls to root (the spool).

Values that change while the site runs or that tests replace (SELF_IP, HOST, portal_call, ...) are read as core.NAME
in the other modules, never imported by name: a copy would keep the old value."""

import hashlib
import hmac
import os
import re
import secrets
import socket
import threading
import time

import sbcommon as sb

CFG = sb.load_config()


def _form_key():
    """The key that signs form tokens. Kept in the web service's own spool folder so open pages keep working
    across restarts (updates restart this service); a fresh random key if that folder isn't writable."""
    path = os.path.join(sb.SPOOL, ".form-key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) == 32:
            return key
    except OSError:
        pass
    key = secrets.token_bytes(32)
    try:
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    return key


SECRET = _form_key()
HOST = socket.gethostname()
BRAND = sb.brand(CFG)
SELF_IP = None
OWNER_TS_ID = ""  # the Tailscale user that owns this machine (= the owner), filled in main()
PUBLIC = sb.public_url(CFG)  # "" = public front door off: everything below behaves as before
CF = sb.public_mode(CFG) == "cloudflare"  # identity = Cloudflare Access email, no sessions/device links


def token_for(ip, ts_id):
    return hmac.new(SECRET, f"{ip}|{ts_id}".encode(), hashlib.sha256).hexdigest()


def existing_account(ts_id):
    for name, rec in sb.friend_users().items():
        if rec.get("ts_id") == ts_id:
            return name, rec
    return None, None


def spool_call(req, wait=30):
    """Hand a request to the root provisioner and wait for its answer."""
    rid = secrets.token_hex(12)
    sb.write_json(os.path.join(sb.SPOOL, f"req-{rid}.json"), dict(req, ts=int(time.time())), mode=0o600)
    res_path = os.path.join(sb.SPOOL, f"res-{rid}.json")
    deadline, nap = time.time() + wait, 0.02
    while time.time() < deadline:
        time.sleep(nap)
        nap = min(0.25, nap * 1.5)  # most answers take ~0.1-0.3 s: look often at first, then back off
        res = sb.read_json(res_path)
        if res is not None:
            try:
                os.unlink(res_path)
            except OSError:
                pass
            return res
    return {"ok": False, "error": "this machine is busy; try again in a minute"}


def portal_call(ip, who, action, **kw):
    # logins wait ~25 s for a code; T3's very first start downloads it
    wait = {"status": 30, "t3": 240, "t3app": 240, "t3app-all": 290, "peer-login": 200, "peer-check": 120,
            "skills-repo": 600, "account-share": 300}.get(action, 90)
    if who.get("cf_jwt"):  # cloudflare mode: root re-verifies the Access token itself
        return spool_call(dict({"action": action, "cf_jwt": who["cf_jwt"]}, **kw), wait=wait)
    return spool_call(dict({"action": action, "ip": ip, "ts_id": who["id"]}, **kw), wait=wait)


def here_name():
    """This machine's one name on every page: its name in BOXES (what the Machines tab and the other machines call it),
    else its hostname. The header, the Account tab and the Machines tab all use this."""
    with peers_lock:
        lst = list(BOX_LIST)
    if not lst:
        try:
            lst = list(sb.boxes(CFG).items())
        except Exception:  # noqa: BLE001 - a bad BOXES line must not take a page down
            lst = []
    ip = SELF_IP or (_TS_IP[0] if _TS_IP else "")
    return next((n for n, i in lst if ip and i == ip), HOST)


USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SERVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")  # same rule as `box _portal` and sharedbox-admin
BOX_LIST = []    # [(name, ip)] from BOXES, in its order (this machine included)
peers_lock = threading.Lock()


def box_ip():
    """The address friends' devices reach this machine by: its Tailscale IP. Friends who joined the owner's tailnet
    as shared-in users can't resolve the short MagicDNS name, so it is never used in an address."""
    if SELF_IP:
        return SELF_IP
    if not _TS_IP:
        _TS_IP.append(sb.tailscale_ip4() or "")
    return _TS_IP[0] or HOST


_TS_IP = []


def dashboard_url():
    return PUBLIC + "/_box/me" if PUBLIC else f"http://{box_ip()}:{CFG['WEB_PORT']}/me"


def plain_ip(ip):
    """A client's address without the prefix a dual-stack socket gives IPv4 ones."""
    return ip.removeprefix("::ffff:")


def many_machines():
    """More than one treehouse machine (BOXES): the setup prompt covers all of them by default."""
    with peers_lock:
        return len(BOX_LIST) > 1


PROJECT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")  # same rule as lib/sbprojects.py and sharedbox-admin
ARCHIVE_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/ -]{0,120}")


def live_ssh_host():
    """SSH_HOST as it is now (`sharedbox-admin cloudflare ssh` writes it while we run), "" when SSH is off."""
    return sb.ssh_host(sb.load_config())
