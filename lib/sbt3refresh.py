"""The named standby's periodic T3 copy. Root schedules and records, the site account does all I/O."""

import json
import os
import subprocess
import sys
import time

import sbcommon as sb
import sbfed

STATE = os.path.join(sb.STATE_DIR, "t3-standby.json")
LIMIT = 2100
RETRY = 1200


def enabled(cfg):
    return str(cfg.get("SUCCESSOR_COPIES") or "").strip().lower() == "on"


def target(cfg):
    name = str(cfg.get("SUCCESSOR_STANDBY") or "").strip()
    return name if enabled(cfg) and name in sb.boxes(cfg) else ""


def status(cfg, now):
    name = target(cfg)
    if not name:
        return {"state": "unnamed" if enabled(cfg) else "off"}
    rec = sb.read_json(STATE, {}) or {}
    if rec.get("standby") != name:
        return {"state": "waiting", "standby": name}
    if rec["state"] == "running" and now - rec["attempt"] > LIMIT:
        rec.update(state="failed", error="The last transfer stopped before it finished.")
    if rec["state"] == "saved" and now - rec["saved"] > 7200 * sb.backup_every(cfg):
        rec.update(state="stale", error="The last verified transfer is overdue.")
    return rec


def _notify(cfg, rec, now):
    if rec.get("notified") and 0 <= now - rec["notified"] < 86400:
        return
    name = rec["standby"]
    title = f"T3 history on {name} could not be refreshed"
    text = rec["error"] + " The standby will retry. Check box copies status on that machine."
    req = {"id": f"t3-copy:{name}:{now}", "title": title, "text": text, "kind": "decision"}
    try:
        sent = subprocess.run([os.path.join(sb.LIB_DIR, "sharedbox-recovery"), "emergency"],
                              input=json.dumps(req), text=True, timeout=60, capture_output=True).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        sent = False
    if not sent:
        from sbadminjoin import tell_owner
        tell_owner(cfg, title, text, urgent=True)
    rec["notified"] = now


def _failed(cfg, rec, now, why):
    rec.update(state="failed", error=why)
    sb.write_json_durable(STATE, rec)
    _notify(cfg, rec, now)
    sb.write_json_durable(STATE, rec)


def schedule(cfg):
    """Called by the ten-minute janitor. No background job or network check by default."""
    name = target(cfg)
    if not name:
        return
    from sbadmincore import fed_me
    if fed_me(cfg) != name or sbfed.role(cfg, me=name) != "secondary":
        return
    now = int(time.time())
    rec = status(cfg, now)
    gap = {"running": LIMIT, "saved": 3600 * sb.backup_every(cfg)}.get(rec["state"], RETRY)
    if rec.get("attempt") and 0 <= now - rec["attempt"] < gap:
        return
    if rec["state"] == "failed" and not rec.get("notified"):
        _notify(cfg, rec, now)
    rec.update(state="running", attempt=now)
    rec.pop("error", None)
    sb.write_json_durable(STATE, rec)
    try:
        cmd = ["systemd-run", "--quiet", "--collect", "--unit=sharedbox-t3-standby",
               f"--property=RuntimeMaxSec={LIMIT}", "--property=Nice=10", "--property=IOWeight=20",
               "--", sys.executable, "-I", os.path.join(sb.LIB_DIR, "sharedbox-janitor"), "standby-copy"]
        if subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    _failed(cfg, rec, now, "Could not start the background transfer.")


def _owner_command(owner, action, source):
    return ["setpriv", f"--reuid={owner.pw_uid}", f"--regid={owner.pw_gid}", "--init-groups",
           "--reset-env", "--no-new-privs", "--", "/usr/bin/env", "SHAREDBOX_PRIMARY_SNAPSHOT=1",
           "PATH=/usr/local/bin:/run/current-system/sw/bin:/usr/bin:/bin",
           sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "copies", action, source]


def refresh(cfg):
    """Recheck the destination locally, then only follow a single fresh signed primary claim."""
    from sbadmincore import fed_state, handover_state
    name = target(cfg)
    now = int(time.time())
    rec = status(cfg, now)
    if not name or rec["state"] != "running" or not 0 <= now - rec["attempt"] < LIMIT:
        return
    boxes = sb.boxes(cfg)
    if sb.tailscale_ip4() != boxes[name] or sbfed.role(cfg, me=name) != "secondary":
        return _failed(cfg, rec, now, "Could not confirm this machine is the selected standby.")
    docs = {p: d for p, d in fed_state()["docs"].items() if p in boxes and p != name}
    from sbadminjoin import book_load, main_followed
    followed, clash = main_followed(docs, now)
    mains = sbfed.primaries(docs, now)
    if (len(mains) != 1 or clash or followed != mains[0] or book_load().get("main") != followed
            or not -300 <= now - int(docs[mains[0]]["ts"]) <= 1800
            or handover_state().get("pending") or (docs[mains[0]].get("handover") or {}).get("pending")):
        return _failed(cfg, rec, now, "No single current main machine could be confirmed.")
    source = mains[0]
    if rec.get("source") != source:
        rec.pop("saved", None)
    rec["source"] = source
    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid:
        return _failed(cfg, rec, now, "There is no site owner account to receive the history.")
    cmd = _owner_command(owner, "fetch", source)
    try:
        ok = subprocess.run(cmd, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=1900).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        return _failed(cfg, rec, int(time.time()), f"Could not fetch and verify the history from {source}. "
                       "Check the owner account's SSH link, available space and the source history.")
    rec.update(state="saved", saved=rec["attempt"])
    rec.pop("notified", None)
    sb.write_json_durable(STATE, rec)


def report(cfg, me, now):
    """Public subset of the last successful transfer. Never include account names or error messages."""
    if target(cfg) != me:
        return None
    try:
        rec = status(cfg, now)
        source, saved = rec.get("source"), rec.get("saved")
        if source not in sb.boxes(cfg) or source == me or type(saved) is not int:
            return None
        if not 0 <= now - saved <= 7200 * sb.backup_every(cfg):
            return None
        return {"source": source, "saved": saved, "t3": sb.t3_box_version(),
                "free_gb": sb.disk_free()[1] // 10**9, "locked": "BOX_ROLE" in sb.nix_settings()}
    except (KeyError, OSError, TypeError, ValueError):
        return None


def evidence(cfg, main, doc, now):
    """A report names the current main and expires independently of its signed roster."""
    item = doc.get("t3_copy")
    if not main or doc.get("role") != "secondary" or not isinstance(item, dict) or item.get("source") != main:
        return None
    saved, ts, free, version = item.get("saved"), doc.get("ts"), item.get("free_gb"), item.get("t3")
    if (type(ts) is not int or type(saved) is not int or not -300 <= now - ts <= 1800
            or not 0 <= now - saved <= 7200 * sb.backup_every(cfg) or saved > ts
            or type(free) is not int or not 0 <= free < 2**53 or type(item.get("locked")) is not bool
            or not isinstance(version, str) or (version and not sb.T3_VERSION_RE.fullmatch(version))):
        return None
    return {"saved": saved, "free_gb": free, "t3": version, "locked": item["locked"]}


def locally_verified(cfg, me, main, *, rehearse=False):
    """Inspect the actual standby file as its owner before a copy-dependent handoff."""
    rec = report(cfg, me, int(time.time()))
    if not rec or rec["source"] != main or rec["locked"] or not rec["t3"]:
        return False
    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid:
        return False
    try:
        action = "rehearse" if rehearse else "check"
        return subprocess.run(_owner_command(owner, action, main), cwd="/", stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=180 if rehearse else 45).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
