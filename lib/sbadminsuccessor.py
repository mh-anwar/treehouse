"""Root-side management for the Successor rule (`box successor`, docs/successor.md)."""

import glob
import os
import subprocess
import time

import sbcommon as sb
import sbfed
import sbfollow
import sbsuccessor
from sbadmincore import fed_me, fed_state, handover_state
from sbadminmain import followed_primaries

WITNESS_SIGNERS = "/etc/sharedbox/successor/witness_signers"
CONF_REL = os.path.join("successor", "config.json")
AUTH_PATH = os.path.join(sb.STATE_DIR, sbsuccessor.AUTHORITY_REL)
CONF_PATH = os.path.join(sb.STATE_DIR, CONF_REL)


def _load_conf():
    d = sb.read_json(CONF_PATH, {}) or {}
    return d if isinstance(d, dict) else {}


def _save_conf(d):
    os.makedirs(os.path.dirname(CONF_PATH), mode=0o700, exist_ok=True)
    sb.write_json_durable(CONF_PATH, d, mode=0o600)


def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def successor_status(cfg):
    """Complete plain status of the Successor rule for CLI and dashboard."""
    boxes, me, now = sb.boxes(cfg), fed_me(cfg), time.time()
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    copies_on = str(cfg.get("SUCCESSOR_COPIES") or "off").strip().lower() == "on"
    witness = str(cfg.get("SUCCESSOR_WITNESS") or "").strip()
    sconf = _load_conf()
    prefer = str(sconf.get("prefer") or "")
    excluded = set(sconf.get("excluded") or ())
    auth = sb.read_json(AUTH_PATH, {}) or {}
    role = sbsuccessor.effective_role(cfg, sb.STATE_DIR, me)
    mains = [me] if role == "primary" else followed_primaries(cfg, now)
    main = auth.get("main") if mode in ("watch", "active") and auth.get("main") else (mains[0] if len(mains) == 1 else "")

    docs = fed_state()["docs"]
    candidates = []
    for name in sorted(boxes):
        if name == main:
            continue
        d = docs.get(name) or {}
        rec_ts = int(d.get("ts") or 0) if name != me else int(now)
        maint = bool(d.get("maintenance"))
        candidates.append({
            "name": name,
            "excluded": name in excluded,
            "maintenance": maint,
            "hold": False,
            "role_locked": ("BOX_ROLE" in sb.nix_settings()) if name == me else False,
            "handover_busy": bool(handover_state().get("pending")) if name == me else False,
            "version_ok": True,
            "records_complete": bool(rec_ts) or name == me,
            "records_ts": rec_ts,
            "disk_free_gb": None,
            "has_copy": False,
        })
    ranked, ineligible = sbsuccessor.rank_candidates(candidates, now, prefer=prefer, copies_on=copies_on)
    return {
        "ok": True,
        "mode": mode,
        "copies": "on" if copies_on else "off",
        "witness": witness,
        "me": me,
        "main": main,
        "epoch": int(auth.get("epoch") or 0),
        "forced": bool(auth.get("forced")),
        "prefer": prefer,
        "excluded": sorted(excluded),
        "order": [m["name"] for m in ranked],
        "ineligible": ineligible,
        "moves": ["accounts", "invites", "website", "phone alerts", "role-following servers"],
        "stays": ([] if copies_on else ["T3 chats and projects (copies are off)"]),
        "role_locked": "BOX_ROLE" in sb.nix_settings(),
    }


def successor_test(cfg):
    """Read-only readiness check: reports everything that would block a takeover without changing anything."""
    st = successor_status(cfg)
    issues = []
    if len(sb.boxes(cfg)) < 2:
        issues.append("Only one machine is linked; Successor needs at least two machines.")
    if st["role_locked"]:
        issues.append("This machine's role is fixed in its NixOS settings and cannot move automatically.")
    if st["mode"] == "active" and not st["witness"]:
        issues.append("Automatic takeover requires an outside witness URL; without one only the manual button works.")
    if not os.path.isfile(WITNESS_SIGNERS):
        issues.append("The trusted key of the outside witness is missing.")
    if not st["order"]:
        issues.append("No standby machine is currently eligible to take over.")
    for name, why in sorted(st["ineligible"].items()):
        issues.append(f"{name} is not eligible to take over: {why}.")
    # Check local role-following units readiness across user unit directories
    svcs = []
    for udir in glob.glob("/home/*/.config/systemd/user"):
        svcs.extend(sbfollow.parse_follows_units(udir))
    if svcs:
        issues += sbfollow.fleet_readiness_issues({st["me"]: sbfollow.check_local_readiness(svcs)})
    return {"ok": True, "ready": not issues, "issues": issues, "status": st,
            "message": "All Successor checks passed." if not issues else f"Found {len(issues)} issue(s) to fix."}


def successor_action(cfg, req, by):
    """Handle root admin requests for `box successor ...`."""
    op = str(req.get("op") or "status")
    arg = str(req.get("arg") or "").strip()
    me, boxes = fed_me(cfg), sb.boxes(cfg)
    if op == "status":
        return successor_status(cfg)
    if op == "test":
        return successor_test(cfg)
    if op in ("watch", "on", "active"):
        if "BOX_ROLE" in sb.nix_settings():
            return {"ok": False, "error": "Remove BOX_ROLE from this machine's NixOS settings before arming Successor."}
        target_mode = "watch" if op == "watch" else "active"
        witness = str(req.get("witness") or cfg.get("SUCCESSOR_WITNESS") or "").strip()
        if target_mode == "active" and not witness:
            return {"ok": False, "error": "Automatic mode requires an outside witness (or use watch mode first)."}
        if witness and not os.path.isfile(WITNESS_SIGNERS):
            return {"ok": False, "error": "Install the trusted key of the outside witness before enabling it."}
        cur_role = sbfed.role(cfg)
        main_now = me if cur_role == "primary" else (followed_primaries(cfg, time.time()) or [""])[0]
        if not main_now:
            return {"ok": False, "error": "Cannot arm Successor while the current main machine is unknown."}
        auth = sb.read_json(AUTH_PATH, {}) or {}
        if not auth.get("epoch"):
            ws = sbsuccessor.WitnessState.bootstrap(main_now, sorted(boxes), _boot_id(), time.time(),
                                                    homes=sbsuccessor.default_homes(main_now, copies_on=False))
            os.makedirs(os.path.dirname(AUTH_PATH), mode=0o700, exist_ok=True)
            sb.write_json_durable(AUTH_PATH, ws.snapshot(), mode=0o600)
        # Arming fail-safe in active mode: write BOX_ROLE=secondary so an older system boot never acts as primary
        updates = {"SUCCESSOR_MODE": target_mode}
        if target_mode == "active":
            updates["BOX_ROLE"] = "secondary"
        if witness:
            updates["SUCCESSOR_WITNESS"] = witness
        sb.set_config(updates)
        if os.path.isdir("/run/systemd/system"):
            subprocess.run(["systemctl", "enable", "--now", "sharedbox-successor.service"],
                           capture_output=True, check=False, timeout=15)
        sb.log_event("successor_mode", by, mode=target_mode)
        return {"ok": True, "mode": target_mode,
                "message": f"Successor rule set to {target_mode}. Copies remain off until turned on separately."}
    if op == "off":
        auth = sb.read_json(AUTH_PATH, {}) or {}
        restored_role = "primary" if auth.get("main") == me else "secondary"
        if "BOX_ROLE" not in sb.nix_settings():
            sb.set_config({"SUCCESSOR_MODE": "off", "BOX_ROLE": restored_role})
        else:
            sb.set_config({"SUCCESSOR_MODE": "off"})
        if os.path.isdir("/run/systemd/system"):
            subprocess.run(["systemctl", "disable", "--now", "sharedbox-successor.service"],
                           capture_output=True, check=False, timeout=15)
        sb.log_event("successor_mode", by, mode="off")
        return {"ok": True, "mode": "off", "message": f"Successor rule is now off (this machine is {restored_role})."}
    if op == "witness":
        sb.set_config({"SUCCESSOR_WITNESS": arg})
        return {"ok": True, "witness": arg,
                "message": f"Witness set to {arg}." if arg else "Witness cleared."}
    if op in ("prefer", "exclude", "allow"):
        if arg not in boxes:
            return {"ok": False, "error": f"{arg or 'That'} is not one of the linked machines."}
        sconf = _load_conf()
        excl = set(sconf.get("excluded") or ())
        if op == "prefer":
            sconf["prefer"] = arg
            excl.discard(arg)
        elif op == "exclude":
            excl.add(arg)
            if sconf.get("prefer") == arg:
                sconf["prefer"] = ""
        elif op == "allow":
            excl.discard(arg)
        sconf["excluded"] = sorted(excl)
        _save_conf(sconf)
        return {"ok": True, "message": f"Updated Successor preference for {arg}."}
    if op == "take":
        if not req.get("confirmed_off"):
            return {"ok": False,
                    "error": "Manual takeover requires explicit confirmation that the old main machine is switched off."}
        if "BOX_ROLE" in sb.nix_settings():
            return {"ok": False, "error": "This machine's role is fixed in its NixOS settings."}
        prev = sb.read_json(AUTH_PATH, {}) or {}
        new_auth = sbsuccessor.forced_authority(
            me, prev.get("epoch") or 0, sorted(boxes), _boot_id(), by=by or "owner",
            homes=sbsuccessor.default_homes(me, copies_on=str(cfg.get("SUCCESSOR_COPIES") or "off") == "on"),
        )
        os.makedirs(os.path.dirname(AUTH_PATH), mode=0o700, exist_ok=True)
        sb.write_json_durable(AUTH_PATH, new_auth, mode=0o600)
        if str(cfg.get("SUCCESSOR_MODE") or "off") == "off":
            sb.set_config({"BOX_ROLE": "primary"})
        sb.log_event("successor_forced_takeover", by, epoch=new_auth["epoch"])
        return {"ok": True, "epoch": new_auth["epoch"], "forced": True,
                "message": f"{me} took over the main role (epoch {new_auth['epoch']}, marked as forced). "
                           "Chats from the old machine remain on its disk until it returns."}
    return {"ok": False, "error": f"Unknown successor action: {op}"}
