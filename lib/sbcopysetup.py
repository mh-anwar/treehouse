"""Local owner opt-in to scheduled standby copies. No role or SSH permissions change."""

import time

import sbcommon as sb
import sbfed
import sbt3refresh


def configure(cfg, by, enable, source):
    from sbadmincore import fed_me

    def refused(reason):
        return {"ok": False, "error": reason}

    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid or by != owner.pw_name:
        return refused("Only the site owner account can change T3 history copies.")
    if str(cfg.get("SUCCESSOR_MODE") or "").lower() == "active":
        return refused("Turn automatic takeover off before changing history copies.")
    if {"SUCCESSOR_COPIES", "SUCCESSOR_STANDBY"} & sb.nix_settings().keys():
        return refused("History copies are fixed by this machine's NixOS settings. Change them there.")
    if not enable:
        if source:
            return refused("Use box copies disable on the standby, without a machine name.")
        sb.set_config({"SUCCESSOR_COPIES": "off", "SUCCESSOR_STANDBY": ""})
        sb.log_event("standby_copies_disabled", by)
        return {"ok": True, "message": "No new copies will start. Saved histories and any transfer in progress are kept."}

    boxes, me = sb.boxes(cfg), fed_me(cfg)
    if not source or source == me or source not in boxes or me not in boxes:
        return refused("Run box copies enable MAIN on a linked standby, naming the current main machine.")
    if sb.tailscale_ip4() != boxes[me] or sbfed.role(cfg, me=me) != "secondary":
        return refused("Only a linked secondary machine can receive scheduled copies.")
    if sbt3refresh.confirmed_main(boxes, me, int(time.time())) != source:
        return refused("The signed machine list does not confirm that main machine yet. Check box machines and try again.")
    sb.set_config({"SUCCESSOR_COPIES": "on", "SUCCESSOR_STANDBY": me})
    sb.log_event("standby_copies_enabled", by, machine=me)
    sbt3refresh.schedule(sb.load_config())
    return {"ok": True, "message": f"{me} will copy T3 history for the site owner account from the confirmed main machine "
            f"every {sb.backup_every(cfg)} hours. Check box copies status for the result. No services will move."}


def refresh(cfg, by, arg):
    """Request an extra transfer and restore drill without changing where copies go."""
    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid or owner.pw_name != by:
        return {"ok": False, "error": "Only the site owner account can request a history refresh."}
    if arg:
        return {"ok": False, "error": "Run box copies refresh on the selected standby without a machine name."}
    state = sbt3refresh.schedule(cfg, requested=True)
    if state == "started":
        return {"ok": True, "message": "Requested a fresh history copy and restore test. Check box copies status for the result."}
    reasons = {"off": "Run this on the selected standby with scheduled history copies enabled.",
               "busy": "A transfer is already starting or running. Check box copies status.",
               "recent": "Wait at least 20 minutes after the last attempt finishes. Check box copies status."}
    return {"ok": False, "error": reasons.get(state, "Could not start the transfer. Check box copies status.")}
