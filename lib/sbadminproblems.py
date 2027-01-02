"""Root's side of `box problems`: the switch, and an agent's one question to the owner."""

import json
import os
import re
import socket
import subprocess
import time

import sbcommon as sb

from sbproblems import ASK_AGAIN, ASKED
ASK_MAX = 400


PLAIN = (r"`|/etc/|/var/|/usr/|\bsudo\b|sharedbox|systemctl|journalctl|\b(stderr|SIGTERM|inode|daemon|config file)\b")


def problems_action(cfg, by, req):
    op = str(req.get("op") or "")
    if op == "stewards" and req.get("mode") in ("on", "off"):
        mode = req["mode"]
        try:
            sb.set_config({"PROBLEM_STEWARDS": mode})
        except sb.LockedSetting:
            return {"ok": False, "error": "Change the steward setting in the NixOS configuration."}
        sb.log_event("problem_stewards", by, mode=mode)
        return {"ok": True, "message": f"Service problem threads switched {mode}. They also need box problems on."}
    if op in ("on", "off"):
        try:
            sb.set_config({"PROBLEM_AGENT": op})
        except sb.LockedSetting:
            if sb.problem_agent(cfg) != (op == "on"):
                return {"ok": False, "error": "This is fixed in this machine's NixOS configuration; change it there."}
        sb.log_event("problem_agent", by, mode=op)
        return {"ok": True, "message": f"Problems going to an agent is {op} on this machine."}
    if op == "ask":
        return ask_owner(cfg, req)
    if op == "tell":
        return tell_owner(cfg, req)
    if op == "steps":   # `box news --check`: the hourly look at what the update needs, now
        import sbnews
        return {"ok": True, "steps": sbnews.check(cfg)}
    if op == "standby":
        return standby_set(cfg, by, req.get("name"))
    return {"ok": False, "error": "Choose on or off."}


def email_notice(cfg, key, title, text):
    """Mail is an additional notification channel. Only the linked private chat can instruct an agent."""
    import sbmail
    try:
        if sbmail.configured(cfg):
            sbmail.send(cfg, title, f"{text}\n\nProblem {key[:6]}. Open your Telegram inbox and choose Ask my agent "
                        "to follow up. Email replies do not start work.", retry=True)
    except Exception as e:  # noqa: BLE001 - the inbox delivery succeeded, never repeat it because mail failed
        sb.log_event("problem_mail_failed", None, key=key, error=type(e).__name__)


def ask_owner(cfg, req, now=None):
    """One plain message with one decision, in the owner account's inbox (and Telegram). Each problem asks once a month at most,
    whichever machine its agent runs on."""
    import sbfed
    import sbmsg
    import sbproblems
    now = int(now or time.time())
    key, on = str(req.get("key") or ""), str(req.get("on") or "")
    text = sbproblems.clean(req.get("text"), ASK_MAX)
    own = sb.owner_account(cfg)
    if not sb.problem_agent(cfg):
        return {"ok": False, "error": "Problems aren't handed to an agent on this machine, so it asks nothing."}
    if re.search(PLAIN, text) or not re.search(r"[.?!]\s", text):
        return {"ok": False, "error": "The owner isn't technical. Write it again in everyday words: what happened, then the one "
                                      "thing they have to do. No commands, no file names."}
    if not sbproblems.KEY_RE.fullmatch(key) or not text or not own or sbfed.role(cfg) != "primary":
        return {"ok": False, "error": "That question can't be sent from here."}
    d = os.path.dirname(ASKED)
    os.makedirs(d, mode=0o750, exist_ok=True)
    with sb.file_lock(ASKED + ".lock", wait=20):
        asked = {k: t for k, t in (sb.read_json(ASKED, {}) or {}).items() if now - t < ASK_AGAIN}
        if key in asked:
            return {"ok": True, "sent": False, "message": "The owner was already asked about this one. Nothing new was sent."}
        where = on if on in sb.boxes(cfg) else "your machines"
        first = re.split(r"(?<=[.?!])\s", text)[0]   # what happened: the first sentence is the title
        title = first if len(first) <= 60 else first[:57].rsplit(" ", 1)[0] + "..."
        sbmsg.deliver_system(own.pw_name, title, {
            "context": text, "via": "problems", "problem": key[:6], "from": f"The agent on {where} that looked into it."},
            level="high", as_root=os.geteuid() == 0)
        asked[key] = now
        sb.write_json(ASKED, asked, mode=0o600)
    email_notice(cfg, key, title, text)
    sb.log_event("problem_asked", own.pw_name, key=key)
    return {"ok": True, "sent": True, "message": "The owner has your question."}


def tell_owner(cfg, req, now=None):
    """An emergency no agent got solved (sbproblems.for_owner), in fixed words. Shares the once-a-month note with the
    agent's own question, so one problem is one message whoever sends it."""
    import sbfed
    import sbmsg
    import sbproblems
    now = int(now or time.time())
    key, kind, on = (str(req.get(k) or "") for k in ("key", "kind", "on"))
    own = sb.owner_account(cfg)
    if not sb.problem_agent(cfg) or not own or sbfed.role(cfg) != "primary" or not sbproblems.KEY_RE.fullmatch(key) \
            or kind not in sbproblems.URGENT + sbproblems.PERSON or on not in {*sb.boxes(cfg), socket.gethostname()}:
        return {"ok": False, "error": "That can't be sent from here."}
    os.makedirs(os.path.dirname(ASKED), mode=0o750, exist_ok=True)
    with sb.file_lock(ASKED + ".lock", wait=20):
        asked = {k: t for k, t in (sb.read_json(ASKED, {}) or {}).items() if now - t < ASK_AGAIN}
        if sbproblems.asked(key, now, req["since"] if type(req.get("since")) is int else 0):
            return {"ok": True, "sent": False}
        link, own_server = "", False
        if kind in sbproblems.PERSON:   # linked machines are on one tailnet: this one's server is that one's too
            import sbwarn
            own_server = sbwarn.own_server(sbwarn.tailscale_api("prefs"))
            if on == sbfed.self_name(sb.boxes(cfg), sb.tailscale_ip4(), socket.gethostname()):
                link = sbwarn.sign_in_link()
        title, text = sbproblems.plain(kind, on, str(req.get("why") or ""), link, own_server)
        if kind in ("disk-errors", "disk-health"):
            import sbrecord
            try:
                doc = sb.read_json(sbrecord.view_path(sb.STATE_DIR, own.pw_name), {})
                hint = sbrecord.replacement(doc, on, now)
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                hint = ""  # an incomplete record must never suppress the warning
            if hint:
                text += " " + hint
        sbmsg.deliver_system(own.pw_name, title[:60], {"context": text, "via": "problems", "problem": key[:6]}, level="high",
                             as_root=os.geteuid() == 0)
        asked[key] = now
        sb.write_json(ASKED, asked, mode=0o600)
    email_notice(cfg, key, title, text)
    sb.log_event("problem_asked", own.pw_name, key=key)
    return {"ok": True, "sent": True}


def standby_set(cfg, by, name):
    """`box problems standby [NAME|off]` on the main machine: which machine may message the owner by phone when this one
    is dead. It gets a copy of the bot's sign-in; every machine is told now, and the ones that are off later."""
    import sbemergency
    import sbfed
    boxes = sb.boxes(cfg)
    me = sbfed.self_name(boxes, sb.tailscale_ip4(), socket.gethostname())
    if sbfed.role(cfg) != "primary":
        return {"ok": False, "error": "Run this on the main machine: only it has the Telegram bot."}
    if name is None:
        now = sbemergency.standby(cfg, True)
        left = (sb.read_json(sbemergency.SENT, {}) or {}).get("left") or []
        return {"ok": True, "message": (f"{now} writes to your phone when this machine is dead."
                                        if now else "No machine can write to your phone when this one is dead.")
                + (f" Not told yet: {', '.join(left)}." if left else "")}
    name = "" if name == "off" else str(name)
    if name and (name not in boxes or name == me):
        return {"ok": False, "error": "Choose one of your other machines: " + ", ".join(m for m in boxes if m != me) + "."}
    if name and not sbemergency.make_card(cfg):
        return {"ok": False, "error": "Connect Telegram to your account here first; that is what the other machine uses."}
    try:
        sb.set_config({"EMERGENCY_STANDBY": name or "off"})
    except sb.LockedSetting:
        return {"ok": False, "error": "This is fixed in this machine's NixOS configuration; change it there."}
    sb.log_event("emergency_standby", by, machine=name or "off")
    try:
        r = subprocess.run([os.path.join(sb.LIB_DIR, "sharedbox-recovery"), "standby"], capture_output=True, text=True,
                           timeout=50)
        left = json.loads(r.stdout.strip().splitlines()[-1]).get("left") or []
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        left = [m for m in boxes if m != me]
    said = (f"{name} writes to your phone when this machine is dead." if name else
            "Off: no other machine keeps a copy of the Telegram sign-in." if not left else
            "Off. A copy of the Telegram sign-in is deleted from a machine once it hears this.")
    return {"ok": True, "left": left, "message": said + (
        f" Not told yet: {', '.join(left)}. This machine keeps trying." if left else "")}
