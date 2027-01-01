"""`box successor` and `box copies`: view and manage the Successor rule for machines (docs/successor.md)."""

import json
import subprocess
import sys
import time

import sbcommon as sb
from sbboxask import admin_request
from sbboxcore import BOX, CFG, ME, emit


def _require_owner():
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("Only the owner can change the Successor rule.")


def _format_status(d):
    mode = d.get("mode") or "off"
    main = d.get("main") or "unknown"
    order = d.get("order") or []
    lines = [f"Successor rule: {mode}. " + (f"{main} is the main machine." if d.get("main") else "No current main machine is confirmed.")]
    if order:
        lines.append(("Takeover order: " if mode == "active" else "Standby order for a manual takeover: ") + " -> ".join(order) + ".")
    else:
        lines.append("No eligible standby machine is ready to take over right now.")
    if mode == "active":
        lines.append("Moves: " + ", ".join(d.get("moves") or []) + ".")
    else:
        lines.append("Nothing moves automatically.")
    if d.get("stays"):
        lines.append("Stays behind: " + ", ".join(d["stays"]) + ".")
    lines.append("Outside witness: " + (d.get("witness") or "none (manual button only).") )
    w = d.get("watching")
    if w:
        last = f"last contact {w['last_s']} s ago" if w.get("last_s") is not None else "no contact yet"
        lines.append(f"Watching only, nothing moves by itself: {last}"
                     + (f", now failing: {w['error']}" if w.get("error") else "")
                     + f". This machine would have taken over {w.get('would') or 0} times.")
        if w.get("stops"):
            lines.append(f"The main permit would have expired {w['stops']} times.")
    copies = d.get("app_copies")
    if copies and d.get("main") != d.get("me"):
        lines.append(f"Fresh application copies here: {copies['verified']} of {copies['total']}.")
        if copies.get("outdated"):
            lines.append(f"Warning: {copies['outdated']} older copies would still be restored.")
        if copies["source"] and copies["oldest_s"] is not None:
            lines.append(f"Oldest verified copy from {copies['source']}: {copies['oldest_s']} seconds old.")
    notice = d.get("notice") or {}
    if notice.get("message"):
        lines.append(notice["message"])
        if notice.get("capture"):
            lines.append(f"The copy was {max(0, notice['at'] - notice['capture'])} seconds old at takeover.")
    if d.get("prefer"):
        lines.append(f"Preferred next machine: {d['prefer']}.")
    if d.get("excluded"):
        lines.append("Excluded from taking over: " + ", ".join(d["excluded"]) + ".")
    for name, why in sorted((d.get("ineligible") or {}).items()):
        lines.append(f"  {name} not eligible: {why}")
    return "\n".join(lines)


def _check_standby(main, timeout):
    """Run the regular owner check with its lock, checksum and freshness checks intact."""
    try:
        proc = subprocess.run([sys.executable, "-I", BOX, "copies", "check", main, "--json"],
                              cwd="/", stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        detail = json.loads(proc.stdout)
        if isinstance(detail, dict) and detail.get("busy"):
            return {"state": "busy"}
        if (not proc.returncode and isinstance(detail, dict) and detail.get("ok") is True
                and detail.get("state") == "ok" and detail.get("machine") == main):
            return {"state": "ok", "age_s": detail.get("age_s")}
    except subprocess.TimeoutExpired:
        return {"state": "timeout"}
    except (OSError, ValueError):
        pass
    return {"state": "failed"}


def _owner_test(req):
    """Only short requests use the privileged queue. The caller never sends it a claimed success."""
    import sbt3snapshot as snapshot
    before = admin_request({"action": "successor", "op": "status"}, 60)
    if not before.get("ok"):
        return before
    if before.get("app_copies"):
        return admin_request(req, 60)
    started = time.monotonic()
    target = snapshot.test_target(before)
    standby = target["capture"] is not None
    if standby:
        check = _check_standby(before["main"], snapshot.OWNER_CHECK_SECONDS)
    else:
        check = snapshot.owner_copy(CFG, timeout=snapshot.OWNER_CHECK_SECONDS)
    result = admin_request(dict(req, owner_checks_history=True), 60)
    if not result.get("history_pending") or not result.get("ok"):
        return result
    if snapshot.test_target(result["status"]) != target:
        check = {"state": "switched"}
    elif check.get("state") == "ok":
        # The file check reports its age when opened. Include the scan and second machine request.
        if type(check.get("age_s")) is not int or check["age_s"] < 0:
            check = {"state": "unreadable"}
        else:
            age = check["age_s"] + int(time.monotonic() - started)
            check = {"state": "ok" if age <= 7200 * sb.backup_every(CFG) else "stale", "age_s": age}
    return snapshot.finish_test(result, check, standby=standby)


def cmd_successor(a):
    op = getattr(a, "op", None) or "status"
    import sbsuccessorapp as app
    enrolled = ME.pw_name in app.manifest().get("members", {})
    if op in ("restore", "recovery"):
        if not enrolled:
            sys.exit("This account is not enrolled in the application.")
        try:
            result = app.invoke("restore" if op == "restore" else "report", key=a.arg)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(str(exc))
        print(json.dumps(result) if a.json else result.get("message", "Done."))
        return
    if op not in ("status", "test"):
        _require_owner()
    req = {"action": "successor", "op": op, "arg": getattr(a, "arg", None) or ""}
    if getattr(a, "witness", None):
        req["witness"] = a.witness
    if op == "take":
        req["confirmed_off"] = bool(getattr(a, "i_switched_it_off", False))
        if not req["confirmed_off"]:
            sys.exit("Manual takeover requires --i-switched-it-off to confirm the old main machine is off.")
    owner = sb.owner_account(CFG) if op == "test" else None
    if enrolled and op == "status" and ME.pw_name not in sb.admin_users(CFG):
        res = {"ok": True}
    elif owner and owner.pw_uid == ME.pw_uid and owner.pw_uid:
        res = _owner_test(req)
    else:
        res = admin_request(req, 300 if op == "setup" else 60)
    if enrolled and op == "status":
        try:
            res["application"] = app.invoke("report", key=None)
        except (ValueError, OSError, subprocess.SubprocessError):
            res["application"] = {"message": "The application could not report local work."}
    if a.json:
        print(json.dumps(res, indent=2))
        return
    if not res.get("ok"):
        sys.exit(res.get("error") or "Successor command failed.")
    if op == "status":
        if "mode" in res:
            print(_format_status(res))
        if enrolled:
            print(res["application"].get("message", ""))
        return
    if op == "test":
        print(res.get("message") or "")
        for iss in res.get("issues") or []:
            print("  - " + iss)
        return
    print(res.get("message") or "Done.")


def cmd_copies(a):
    """`box copies`: chat/project copies are off by default, separate from the Successor rule."""
    op = getattr(a, "op", "status")
    if op in ("enable", "disable", "refresh"):
        _require_owner()
        return emit(admin_request({"action": "successor", "op": "copies-" + op, "arg": a.machine or ""}, 60), a.json)
    if op != "status":
        import sbt3standby
        out = sbt3standby.command(CFG, op, a.machine)
        if op == "export":
            if out:
                sys.exit(out["error"])
            return
        if op == "fetch" and (out.get("busy") or out.get("drill_failed") or out.get("transfer_timeout")):
            print(json.dumps(out) if a.json else out["error"], file=sys.stdout if a.json else sys.stderr)
            if out.get("transfer_timeout"):
                sys.exit(sbt3standby.TRANSFER_TIMEOUT)
            sys.exit(sbt3standby.BUSY if out.get("busy") else sbt3standby.DRILL_FAILED)
        return emit(out, a.json)
    import sbt3refresh
    refresh = sbt3refresh.status(CFG, int(time.time()))
    if refresh.get("standby"):
        msg = f"Scheduled T3 history copies on {refresh['standby']}. Local refresh status is {refresh['state']}."
        if refresh.get("source"):
            msg += f" Source is {refresh['source']}."
        if refresh.get("drill"):
            msg += " Last restore drill " + ("passed." if refresh["drill"]["ok"] else "failed.")
        if refresh.get("error"):
            msg += " " + refresh["error"]
    elif refresh["state"] == "unnamed":
        msg = "No linked standby was selected. Automatic T3 history copies are paused."
    else:
        msg = "T3 history copies are manual. Use box copies fetch MACHINE on the standby."
    return emit({"ok": True, "copies": "on" if sbt3refresh.enabled(CFG) else "off", "refresh": refresh,
                 "message": msg + " Projects and running agents stay on their machines."}, a.json)
