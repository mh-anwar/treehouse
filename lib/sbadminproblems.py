"""Root's side of `box problems`: the switch, and an agent's one question to the owner."""

import os
import time

import sbcommon as sb

ASKED = os.path.join(sb.STATE_DIR, "problems", "asked.json")   # {problem: when the owner was asked about it}
ASK_AGAIN = 30 * 86400
ASK_MAX = 400


def problems_action(cfg, by, req):
    op = str(req.get("op") or "")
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
    return {"ok": False, "error": "Choose on or off."}


def ask_owner(cfg, req, now=None):
    """One plain message with one decision, in the owner's inbox (and Telegram). Each problem asks once a month at most,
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
    if not sbproblems.KEY_RE.fullmatch(key) or not text or not own or sbfed.role(cfg) != "primary":
        return {"ok": False, "error": "That question can't be sent from here."}
    d = os.path.dirname(ASKED)
    os.makedirs(d, mode=0o750, exist_ok=True)
    with sb.file_lock(ASKED + ".lock", wait=20):
        asked = {k: t for k, t in (sb.read_json(ASKED, {}) or {}).items() if now - t < ASK_AGAIN}
        if key in asked:
            return {"ok": True, "sent": False, "message": "The owner was already asked about this one. Nothing new was sent."}
        where = on if on in sb.boxes(cfg) else "your machines"
        sbmsg.deliver_system(own.pw_name, f"A decision for you ({key[:6]})", {
            "context": text, "via": "problems", "from": f"The agent on {where} that works on problem {key[:6]}."},
            level="high", as_root=os.geteuid() == 0)
        asked[key] = now
        sb.write_json(ASKED, asked, mode=0o600)
    sb.log_event("problem_asked", own.pw_name, key=key)
    return {"ok": True, "sent": True, "message": "The owner has your question."}
