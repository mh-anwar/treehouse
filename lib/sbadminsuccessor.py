"""Root-side management for the Successor rule (`box successor`, docs/successor.md)."""

import glob
import json
import os
import subprocess
import time

import sbcommon as sb
import sbfed
import sbfollow
import sbpower
import sbrecovery
import sbsuccessor
import sbsuccessorsite as site
import sbsuccessorgroup as group
import sbt3refresh
import sbt3snapshot
import sbunits
import sbwitness
from sbadmincore import FED_KEY, fed_me, fed_state, handover_state
from sbadminmain import followed_primaries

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


UNIT = "sharedbox-successor.service"
WATCH_NOW = "/run/sharedbox/successor-watch.json"
WATCH_LOG = os.path.join(sb.STATE_DIR, "successor", "watch.jsonl")


def _daemon(on):
    if not os.path.isdir("/run/systemd/system"):
        return
    if on:
        sbunits.enable([UNIT])
        subprocess.run(["systemctl", "restart", UNIT], capture_output=True, check=False, timeout=30)   # reads the settings anew
    else:
        sbunits.disable([UNIT], now=True)


def _watching(now):
    """What the watch saw: {"last_s", "error", "would", "since"}: how often this machine would have taken over."""
    cur = sb.read_json(WATCH_NOW, {}) or {}
    would, stops, since = 0, 0, 0
    try:
        with open(WATCH_LOG) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                since = since or int(e.get("ts") or 0)
                would += e.get("event") == "would_takeover"
                stops += e.get("event") == "would_stop"
    except OSError:
        pass
    return {"last_s": int(now - cur["ts"]) if cur.get("ts") else None, "error": str(cur.get("error") or ""),
            "main": cur.get("main") or "", "would": would, "stops": stops, "since": since}


def witness_offer(cfg):
    """For the main machine's roster: the witness, so the others trust the same one, and whether they watch with it."""
    url, key = str(cfg.get("SUCCESSOR_WITNESS") or "").strip(), sbwitness.trusted_key()
    if not url or not key:
        return None
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    return {"url": url, "key": key, "watch": mode == "watch" or (mode == "active" and bool(group.members()))}


def follow_witness(cfg, offer):
    """A secondary uses the main machine's witness and watches when it does. Never arms anything: that is a command on each
    machine, and an armed machine keeps what it has. Returns what changed."""
    offer = sbwitness.clean_offer(offer)
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    if mode == "active":
        return []
    if not offer:
        if mode == "watch":
            sb.set_config({"SUCCESSOR_MODE": "off"})
            _daemon(False)
            return ["the main machine has no referee any more: watching is off"]
        return []
    out, want = [], "watch" if offer["watch"] else "off"
    if sbwitness.trusted_key() != offer["key"]:
        sbwitness.write_signers(offer["key"])
        out.append("trusts the main machine's referee now")
    if (cfg.get("SUCCESSOR_WITNESS") or "") != offer["url"] or mode != want:
        sb.set_config({"SUCCESSOR_WITNESS": offer["url"], "SUCCESSOR_MODE": want})
        out.append("watches who would take over" if want == "watch" else "uses the main machine's referee; watching is off")
    if out:
        _daemon(want == "watch")
    return out


def successor_setup(cfg, req, by, me, boxes):
    """`box successor setup [--witness URL]` on the main machine: a referee on Cloudflare (or the one at URL), trusted and with
    every linked machine registered. Turns nothing on. Run again after adding a machine."""
    if sbfed.role(cfg) != "primary":
        return {"ok": False, "error": "Run this on the main machine."}
    if len(boxes) < 2:
        return {"ok": False, "error": "Link another machine first."}
    keys = sbwitness.member_keys(me, boxes)
    missing = sorted(set(boxes) - set(keys))
    if missing:
        return {"ok": False, "error": "These machines aren't trusted here yet: " + ", ".join(missing) + ". They are a few "
                                      "minutes after being linked."}
    url, c, token = str(req.get("witness") or "").strip(), None, ""
    try:
        if not url:
            import secrets
            c = sbwitness.cf_client(cfg)
            url, token = sbwitness.cf_install(cfg, c), secrets.token_urlsafe(32)
            sbwitness.cf_secret(cfg, c, token)
        try:
            wait_s = sbsuccessor.wait_params(cfg.get("SUCCESSOR_WAIT_MIN"))[2]
            names = sbwitness.setup(url, me, keys, _boot_id(), FED_KEY, token=token, wait_s=wait_s)
        finally:
            if c:
                sbwitness.cf_secret(cfg, c, None)
    except sbwitness.WitnessError as e:
        lines = "" if c else ("\nIts allowed_signers file needs these lines:\n" + "\n".join(
            sbfed.signer_line(sbwitness.member_id(k), k) for k in keys.values()))
        return {"ok": False, "error": str(e) + lines}
    except Exception as e:  # noqa: BLE001 - CFError and network errors carry a readable text
        return {"ok": False, "error": str(e).splitlines()[0][:300]}
    sb.set_config({"SUCCESSOR_WITNESS": url})
    import sbjoin
    os.makedirs(os.path.dirname(CONF_PATH), mode=0o700, exist_ok=True)     # whom it knows: a machine added later is missing there
    sb.write_json(os.path.join(os.path.dirname(CONF_PATH), "registered.json"), {n: sbjoin.short(k) for n, k in keys.items()}, mode=0o600)
    sb.log_event("successor_setup", by, machines=", ".join(names))
    return {"ok": True, "witness": url, "message": f"The referee knows {len(names)} machines: {', '.join(names)}. Nothing is "
                                                   "turned on. Next: box successor watch"}


def successor_status(cfg):
    """Complete plain status of the Successor rule for CLI and dashboard."""
    boxes, me, now = sb.boxes(cfg), fed_me(cfg), time.time()
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    copies_on = not group.members() and str(cfg.get("SUCCESSOR_COPIES") or "off").strip().lower() == "on"
    witness = str(cfg.get("SUCCESSOR_WITNESS") or "").strip()
    sconf = _load_conf()
    prefer = str(sconf.get("prefer") or "")
    excluded = set(sconf.get("excluded") or ())
    auth = sb.read_json(AUTH_PATH, {}) or {}
    role = sbsuccessor.effective_role(cfg, sb.STATE_DIR, me)
    mains = [me] if role == "primary" else followed_primaries(cfg, now)
    main = mains[0] if len(mains) == 1 else ""
    if mode == "active":
        # The last decision may still name this machine after its local permit expired.
        known = auth.get("main")
        main = known if known and (known != me or role == "primary") else ""

    docs = fed_state()["docs"]

    def recovery_state(filename):
        data = sb.read_json(os.path.join(sb.STATE_DIR, "recovery", filename), {})
        return data if isinstance(data, dict) else {}

    marks = sbrecovery.fleet_marks(boxes, me, docs, recovery_state("maintenance-peers.json"),
                                  recovery_state("maintenance-others.json"), recovery_state("maintenance.json"), now)
    watch = recovery_state("watch.json")
    power = sbpower.read_power(os.path.join(sb.STATE_DIR, sbpower.POWER_REL))
    candidates, reports = [], {}
    version = sb.t3_box_version()
    for name in sorted(boxes):
        if name == main:
            continue
        d = docs.get(name) or {}
        rec_ts = int(d.get("ts") or 0) if name != me else int(now)
        mark = marks.get(name)
        maint = sbrecovery.mark_active(mark, now) and (watch.get(name) or {}).get("maint_done") != mark["at"]
        roster = d if name != me else {"role": role, "ts": int(now), "t3_copy": sbt3refresh.report(cfg, me, now)}
        copy = sbt3refresh.evidence(cfg, main, roster, now)
        if copy:
            reports[name] = copy
        candidates.append({
            "name": name,
            "excluded": name in excluded,
            "maintenance": maint,
            "hold": sbpower.hold_active(power.get("holds"), power.get("machines"), name, now),
            "role_locked": ("BOX_ROLE" in sb.nix_settings()) if name == me else bool(copy and copy["locked"]),
            "handover_busy": bool(handover_state().get("pending")) if name == me else False,
            "version_ok": not copy or not copies_on or bool(version and version == copy["t3"]),
            "records_complete": bool(rec_ts) or name == me,
            "records_ts": rec_ts,
            "disk_free_gb": copy["free_gb"] if copy else None,
            "has_copy": bool(copy),
        })
    ranked, ineligible = sbsuccessor.rank_candidates(candidates, now, prefer=prefer, copies_on=copies_on)
    application = {}
    if group.members():
        report = sb.read_json(group.REPORT, {})
        source = report.get("source")
        epoch = report.get("epoch")
        good = group.ready(cfg, source, epoch) if source and epoch else {}
        available = group.ready(cfg, source, epoch, include_old=True) if source and epoch else {}
        application = {"outdated": len(available) - len(good), "source": source, "epoch": epoch, "total": len(group.members()), "verified": len(good),
                 "oldest_s": int(now - min(available.values())) if available else None}
    return {
        **({"app_copies": application} if application else {}),
        "ok": True,
        "mode": mode,
        "copies": "on" if copies_on else "off",
        "standby_histories": reports,
        "witness": witness,
        "me": me,
        "main": main,
        "epoch": int(auth.get("epoch") or 0),
        "forced": bool(auth.get("forced")),
        "prefer": prefer,
        "excluded": sorted(excluded),
        "order": [m["name"] for m in ranked],
        "ineligible": ineligible,
        "notice": sb.read_json(site.NOTICE, {}),
        "moves": ["public site", "verified application histories" if group.members() else "verified site T3 history", "phone alerts", "role-following servers"],
        "stays": ["running agents, project files, personal T3 homes and work after the last copy"],
        "role_locked": "BOX_ROLE" in sb.nix_settings(),
        **({"watching": _watching(now)} if mode == "watch" else {}),
    }


def successor_test(cfg, *, owner_checks_history=False):
    """Read-only readiness check: reports everything that would block a takeover without changing anything."""
    st = successor_status(cfg)
    issues = []
    if len(sb.boxes(cfg)) < 2:
        issues.append("Only one machine is linked; Successor needs at least two machines.")
    if st["role_locked"]:
        issues.append("This machine's role is fixed in its NixOS settings and cannot move automatically.")
    if st["mode"] != "active":
        issues.append("Automatic takeover is off. Watching records what would happen and leaves services in place.")
    if st["mode"] == "watch":
        watching = st["watching"]
        if watching.get("error") or watching.get("last_s") is None or not 0 <= watching["last_s"] < 120:
            issues.append("The outside witness has no recent successful check.")
    if not st["witness"]:
        issues.append("Automatic takeover requires an outside witness URL; without one only the manual button works.")
    if not os.path.isfile(sbwitness.SIGNERS):
        issues.append("The trusted key of the outside witness is missing.")
    if not st["order"]:
        issues.append("No standby machine is currently eligible to take over.")
    for name, why in sorted(st["ineligible"].items()):
        issues.append(f"{name} is not eligible to take over: {why}.")
    # Only the explicit test may read a full database. Never let a local copy qualify as a remote replica.
    if st.get("app_copies"):
        copies = st["app_copies"]
        if sbfed.role(cfg) == "primary":
            issues.append("Check application copies on the standby. Each machine only reports copies it received.")
        elif copies["verified"] < copies["total"]:
            issues.append("Some members have no fresh verified application history here.")
        if st["mode"] == "active" and (copies["source"], copies["epoch"]) != (st["main"], st["epoch"]):
            issues.append("Wait for copies from the current main and generation.")
        return {"ok": True, "ready": not issues, "issues": issues, "status": st,
                "message": "Application standby ready." if not issues else "Application standby needs attention."}
    reports = st.get("standby_histories") or {}
    usable = [name for name in st["order"] if name in reports]
    if st.get("copies") == "on" and not usable:
        issues.append("A separate T3 history on an eligible standby machine has not been verified.")
    for name in usable:
        drill = reports[name].get("drill")
        if not drill:
            issues.append(f"No recent restore drill was reported by {name}.")
        elif not drill["ok"]:
            issues.append(f"The latest restore drill failed on {name}.")
    # Check local role-following units readiness across user unit directories
    for udir in glob.glob("/home/*/.config/systemd/user"):
        svcs = sbfollow.parse_follows_units(udir)
        if svcs:
            issues += sbfollow.fleet_readiness_issues({st["me"]: sbfollow.check_local_readiness(svcs)})
    result = {"ok": True, "ready": False, "issues": issues, "status": st}
    if owner_checks_history:
        # A long database scan belongs outside the admin spool. This response alone never proves readiness.
        return dict(result, history_pending=True, message="The owner account still needs to check the saved history.")
    standby = st["me"] in usable
    if standby:
        passed = sbt3refresh.locally_verified(cfg, st["me"], st["main"])
        check = {"state": "ok" if passed else "failed"}
    else:
        check = sbt3snapshot.owner_copy(cfg)
    return sbt3snapshot.finish_test(result, check, standby=standby)


def successor_action(cfg, req, by):
    """Handle root admin requests for `box successor ...`."""
    op = str(req.get("op") or "status")
    arg = str(req.get("arg") or "").strip()
    me, boxes = fed_me(cfg), sb.boxes(cfg)
    if op == "status":
        return successor_status(cfg)
    if op == "test":
        owner = sb.owner_account(cfg)
        local = req.get("owner_checks_history") is True and owner and owner.pw_name == by
        return successor_test(cfg, owner_checks_history=bool(local))
    if op == "copies-refresh":
        import sbcopysetup
        return sbcopysetup.refresh(cfg, by, arg)
    if op in ("copies-enable", "copies-disable"):
        import sbcopysetup
        return sbcopysetup.configure(cfg, by, op == "copies-enable", arg)
    if str(cfg.get("SUCCESSOR_MODE")).lower() == "active" and (
            op in ("setup", "witness", "off", "watch") or (op in ("on", "active") and not group.members())):
        return {"ok": False, "error": "The public T3 is under permit control. Fence both machines before removing that control."}
    if op == "setup":
        return successor_setup(cfg, req, by, me, boxes)
    if op in ("on", "active"):
        if handover_state().get("pending"):
            return {"ok": False, "error": "Wait for the manual handover to finish."}
        try:
            (group if group.members() else site).arm(cfg, me, by)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": str(exc)[:240]}
        _daemon(True)
        sb.log_event("successor_mode", by, mode="active")
        return {"ok": True, "message": "Permit control requested. Check box successor for the confirmed main machine."}
    if op == "watch":
        witness = str(req.get("witness") or cfg.get("SUCCESSOR_WITNESS") or "").strip()
        if not witness or not os.path.isfile(sbwitness.SIGNERS):
            return {"ok": False, "error": "Set up the referee first: box successor setup"}
        sb.set_config({"SUCCESSOR_MODE": "watch", "SUCCESSOR_WITNESS": witness})
        _daemon(True)
        sb.log_event("successor_mode", by, mode="watch")
        return {"ok": True, "mode": "watch", "message": "Watching only: nothing moves by itself. The other machines "
                                                        "join in within a few minutes. box successor shows what it saw."}
    if op == "off":
        sb.set_config({"SUCCESSOR_MODE": "off"})
        _daemon(False)
        sb.log_event("successor_mode", by, mode="off")
        return {"ok": True, "mode": "off", "message": "Successor rule is now off."}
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
        if str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower() != "off":
            return {"ok": False, "error": "Turn off the Successor rule before a manual takeover."}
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
        sb.set_config({"BOX_ROLE": "primary"})
        sb.log_event("successor_forced_takeover", by, epoch=new_auth["epoch"])
        return {"ok": True, "epoch": new_auth["epoch"], "forced": True,
                "message": f"{me} took over the main role (epoch {new_auth['epoch']}, marked as forced). "
                           "Chats from the old machine remain on its disk until it returns."}
    return {"ok": False, "error": f"Unknown successor action: {op}"}
