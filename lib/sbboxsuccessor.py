"""`box successor` and `box copies`: view and manage the Successor rule for machines (docs/successor.md)."""

import json
import sys

import sbcommon as sb
from sbboxask import admin_request
from sbboxcore import CFG, ME, emit


def _require_owner():
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("Only the owner can change the Successor rule.")


def _format_status(d):
    mode = d.get("mode") or "off"
    main = d.get("main") or "unknown"
    order = d.get("order") or []
    lines = [f"Successor rule: {mode}. {main} is the main machine."]
    if order:
        lines.append(f"If {main} stops answering, takeover order is: " + " -> ".join(order) + ".")
    else:
        lines.append("No eligible standby machine is ready to take over right now.")
    lines.append("Moves: " + ", ".join(d.get("moves") or []) + ".")
    if d.get("stays"):
        lines.append("Stays behind: " + ", ".join(d["stays"]) + ".")
    lines.append("Outside witness: " + (d.get("witness") or "none (manual button only).") )
    w = d.get("watching")
    if w:
        last = f"last contact {w['last_s']} s ago" if w.get("last_s") is not None else "no contact yet"
        lines.append(f"Watching only, nothing moves by itself: {last}"
                     + (f", now failing: {w['error']}" if w.get("error") else "")
                     + f". This machine would have taken over {w.get('would') or 0} times.")
    if d.get("prefer"):
        lines.append(f"Preferred next machine: {d['prefer']}.")
    if d.get("excluded"):
        lines.append("Excluded from taking over: " + ", ".join(d["excluded"]) + ".")
    for name, why in sorted((d.get("ineligible") or {}).items()):
        lines.append(f"  {name} not eligible: {why}")
    return "\n".join(lines)


def cmd_successor(a):
    op = getattr(a, "op", None) or "status"
    if op not in ("status", "test"):
        _require_owner()
    req = {"action": "successor", "op": op, "arg": getattr(a, "arg", None) or ""}
    if getattr(a, "witness", None):
        req["witness"] = a.witness
    if op == "take":
        req["confirmed_off"] = bool(getattr(a, "i_switched_it_off", False))
        if not req["confirmed_off"]:
            sys.exit("Manual takeover requires --i-switched-it-off to confirm the old main machine is off.")
    res = admin_request(req, 300 if op == "setup" else 60)
    if a.json:
        print(json.dumps(res, indent=2))
        return
    if not res.get("ok"):
        sys.exit(res.get("error") or "Successor command failed.")
    if op == "status":
        print(_format_status(res))
        return
    if op == "test":
        print(res.get("message") or "")
        for iss in res.get("issues") or []:
            print("  - " + iss)
        return
    print(res.get("message") or "Done.")


def cmd_copies(a):
    """`box copies`: chat/project copies are off by default, separate from the Successor rule."""
    state = str(CFG.get("SUCCESSOR_COPIES") or "off").strip().lower()
    out = {
        "ok": True,
        "copies": state,
        "message": ("Chat and project copies are off (default). If the main machine stops, your chats stay on its "
                    "disk and return when it comes back online." if state != "on" else
                    "Chat and project copies are on."),
    }
    return emit(out, a.json)
