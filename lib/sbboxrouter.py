"""`box router`: subscription usage, routing choices, preferences, and thread successor status."""

import json
import sys
import time

import sbrouter
import sbrouterusage
from sbboxcore import CFG, HOME, emit


def _status_data(now=None):
    now = now or time.time()
    st = sbrouterusage.read_state(HOME)
    subs = list((st.get("subs") or {}).values())
    starts = st.get("starts") or {}
    evals = [sbrouter.evaluate(s, now, recent_starts=sbrouter.recent_starts_weight(starts.get(s.get("id")), now))
             for s in sorted(subs, key=lambda x: str(x.get("label") or x.get("id") or ""))]
    return {
        "ok": True,
        "on": sbrouterusage.router_enabled(CFG, HOME),
        "successor_on": sbrouterusage.successor_enabled(CFG, HOME),
        "handoff_mode": sbrouterusage.handoff_mode(CFG, HOME),
        "updated_at": int(st.get("updated_at") or 0),
        "subscriptions": evals,
        "decisions": sbrouterusage.read_decisions(HOME, 15),
    }


def _status_text(d, now=None):
    now = now or time.time()
    lines = []
    if len(d["subscriptions"]) <= 1:
        lines.append("One subscription configured: nothing to choose between.")
    elif not d["on"]:
        lines.append("Smart subscription routing is off (turn on: box router on).")
    else:
        lines.append("Smart subscription routing is on (turn off: box router off).")
    mode_lbl = "lean /pickup thread" if d.get("handoff_mode") == "pickup" else "same-thread switch"
    lines.append("Thread successor: " + (f"on ({mode_lbl})." if d["successor_on"] else f"report only (off; mode: {mode_lbl})."))
    for ev in d["subscriptions"]:
        lines.append("  " + sbrouter.explain_sub(ev, now))
    if d["decisions"]:
        lines.append("Latest routing decisions:")
        for e in reversed(d["decisions"][-10:]):
            who = e.get("title") or e.get("thread") or e.get("tool") or "start"
            to = e.get("label") or e.get("sub") or ""
            lines.append(f"  {who}: {to} - {e.get('why') or ''}")
    return "\n".join(lines)


def _set_pref(name, pref):
    st = sbrouterusage.read_state(HOME)
    subs = st.get("subs") or {}
    target = next((sid for sid, s in subs.items()
                   if sid == name or str(s.get("label") or "").lower() == str(name).lower()), name)
    st.setdefault("prefs", {})[target] = pref
    if target in subs and isinstance(subs[target], dict):
        subs[target]["preference"] = pref
    sbrouterusage.save_state(HOME, st)
    return {"ok": True, "subscription": target, "preference": pref,
            "message": f"Set {target} preference to {pref}."}


def cmd_router(a):
    op = getattr(a, "op", None) or "status"
    if op == "on":
        sbrouterusage.set_flag(HOME, sbrouterusage.ROUTER_ON_REL, True)
        return emit({"ok": True, "on": True, "message": "Smart subscription routing is now on for your account."}, a.json)
    if op == "off":
        sbrouterusage.set_flag(HOME, sbrouterusage.ROUTER_ON_REL, False)
        return emit({"ok": True, "on": False, "message": "Smart subscription routing is now off for your account."}, a.json)
    if op == "successor":
        arg = (a.arg or "").strip().lower()
        if arg not in ("on", "off"):
            sys.exit("Usage: box router successor on|off [--mode pickup|same-thread]")
        mode = getattr(a, "mode", None)
        if mode:
            sbrouterusage.set_handoff_mode(HOME, mode)
        sbrouterusage.set_flag(HOME, sbrouterusage.ROUTER_SUCCESSOR_ON_REL, arg == "on")
        cur_mode = sbrouterusage.handoff_mode(CFG, HOME)
        return emit({"ok": True, "successor_on": arg == "on", "handoff_mode": cur_mode,
                     "message": f"Thread successor is now {'on' if arg == 'on' else 'off'} (mode: {cur_mode})."}, a.json)
    if op in ("prefer", "reserve", "never", "default"):
        if not a.arg:
            sys.exit(f"Usage: box router {op} SUBSCRIPTION")
        pref = "normal" if op == "default" else op
        return emit(_set_pref(a.arg, pref), a.json)
    if op == "why":
        if not a.arg:
            sys.exit("Usage: box router why THREAD")
        hits = [e for e in sbrouterusage.read_decisions(HOME, 200)
                if a.arg in (e.get("thread"), e.get("title"), e.get("session"))]
        if not hits:
            return emit({"ok": False, "error": "No routing decision recorded for that thread."}, a.json)
        last = hits[-1]
        return emit({"ok": True, "decision": last,
                     "message": f"{last.get('label') or last.get('sub')}: {last.get('why') or ''}"}, a.json)
    if op == "continue":
        if not a.arg:
            sys.exit("Usage: box router continue THREAD [--same-thread]")
        import sbroutermoves
        same = bool(getattr(a, "same_thread", False)) and not bool(getattr(a, "new_thread", False))
        res = sbroutermoves.manual_continue(HOME, CFG, a.arg, same_thread=same)
        return emit(res, a.json)
    if op == "refresh":
        sbrouterusage.refresh_usage(HOME)
        d = _status_data()
        return emit(d, a.json, text=_status_text(d))
    d = _status_data()
    if a.json:
        print(json.dumps(d, indent=2))
        return
    print(_status_text(d))


def cmd_router_tick(a):
    """Background tick: refresh official usage readings and scan/handle failed threads."""
    sbrouterusage.refresh_usage(HOME)
    import sbroutermoves
    res = sbroutermoves.tick(HOME, CFG)
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2))
