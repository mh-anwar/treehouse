"""The named standby's periodic T3 copy. Root schedules and records, the site account does all I/O."""

import json
import os
import subprocess
import sys
import time

import sbcommon as sb
import sbfed
import sbt3snapshot
import sbt3standby

STATE = os.path.join(sb.STATE_DIR, "t3-standby.json")
# The primary and SSH retain their own hard transfer deadline. A large
# snapshot can still need a full check and a writable drill on the standby.
VERIFY_SECONDS = sbt3snapshot.OWNER_CHECK_SECONDS
FETCH_SECONDS = sbt3standby.TRANSFER_SECONDS + VERIFY_SECONDS
LIMIT = FETCH_SECONDS + VERIFY_SECONDS + 180  # startup, publication and alerts
LEGACY_LIMIT = 2100
RETRY = 1200
DRILL_INTERVAL = 86400


def enabled(cfg):
    return str(cfg.get("SUCCESSOR_COPIES") or "").strip().lower() == "on"


def target(cfg):
    name = str(cfg.get("SUCCESSOR_STANDBY") or "").strip()
    return name if enabled(cfg) and name in sb.boxes(cfg) else ""


def _deadline(rec):
    return rec.get("deadline", rec["attempt"] + LEGACY_LIMIT)


def status(cfg, now):
    name = target(cfg)
    if not name:
        return {"state": "unnamed" if enabled(cfg) else "off"}
    rec = sb.read_json(STATE, {}) or {}
    if rec.get("standby") != name:
        return {"state": "waiting", "standby": name}
    if rec["state"] == "running" and now >= _deadline(rec):
        # The worker can disappear without recording a result. Use its deadline,
        # not the time a later maintenance pass discovers the interruption.
        rec.update(state="failed", finished=_deadline(rec),
                   error="The last transfer stopped before it finished.")
    if rec["state"] == "saved" and now - rec["saved"] > 7200 * sb.backup_every(cfg):
        rec.update(state="stale", error="The last verified transfer is overdue.")
    return rec


def _notify(cfg, rec, now):
    if rec.get("notified") and 0 <= now - rec["notified"] < 86400:
        return
    name = rec["standby"]
    title = (f"T3 restore drill failed on {name}" if rec.get("state") == "saved" else
             f"T3 history on {name} could not be refreshed")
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


def _failed(cfg, rec, why):
    now = int(time.time())
    rec.update(state="failed", finished=now, error=why)
    sb.write_json_durable(STATE, rec)
    _notify(cfg, rec, now)
    sb.write_json_durable(STATE, rec)


def schedule(cfg, *, requested=False):
    """Serialize the maintenance pass and a manual request before publishing a new attempt."""
    if not target(cfg):
        return "off"
    try:
        with sb.file_lock(STATE + ".lock", wait=0):
            return _schedule(cfg, requested)
    except TimeoutError:
        return "busy"


def _schedule(cfg, requested):
    name = target(cfg)
    from sbadmincore import fed_me
    if fed_me(cfg) != name or sbfed.role(cfg, me=name) != "secondary":
        return "off"
    now = int(time.time())
    rec = status(cfg, now)
    if rec["state"] == "running":
        return "busy"
    if rec["state"] == "failed" and not rec.get("notified"):
        _notify(cfg, rec, now)
        sb.write_json_durable(STATE, rec)
    # A transfer can take longer than RETRY. Space attempts from completion,
    # while preserving the original capture time for freshness and cadence.
    finished = rec.get("finished", rec.get("attempt"))  # pre-upgrade records
    if finished is not None and 0 <= now - finished < RETRY:
        return "recent"
    if not requested and rec["state"] == "saved" and 0 <= now - rec["saved"] < 3600 * sb.backup_every(cfg):
        return "recent"
    rec.pop("finished", None)
    rec.update(state="running", attempt=now, deadline=now + LIMIT)
    rec.pop("error", None)
    if requested:
        rec["rehearse"] = True
    sb.write_json_durable(STATE, rec)
    try:
        cmd = ["systemd-run", "--quiet", "--collect", "--unit=sharedbox-t3-standby",
               f"--property=RuntimeMaxSec={LIMIT}", "--property=Nice=10", "--property=IOWeight=20",
               "--", sys.executable, "-I", os.path.join(sb.LIB_DIR, "sharedbox-janitor"), "standby-copy"]
        if subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0:
            return "started"
    except (OSError, subprocess.TimeoutExpired):
        pass
    _failed(cfg, rec, "Could not start the background transfer.")
    return "failed"


def _owner_command(owner, action, source, *, drill=False):
    return ["setpriv", f"--reuid={owner.pw_uid}", f"--regid={owner.pw_gid}", "--init-groups",
           "--reset-env", "--no-new-privs", "--", "/usr/bin/env", "SHAREDBOX_PRIMARY_SNAPSHOT=1",
           *(["SHAREDBOX_REHEARSE_AFTER_FETCH=1"] if drill else []),
           "PATH=/usr/local/bin:/run/current-system/sw/bin:/usr/bin:/bin",
           sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "copies", action, source]


def confirmed_main(boxes, name, now):
    """Both setup and each transfer require the pinned, current, undisputed main."""
    from sbadmincore import fed_state, handover_state
    docs = {p: d for p, d in fed_state()["docs"].items() if p in boxes and p != name}
    from sbadminjoin import book_load, main_followed
    followed, clash = main_followed(docs, now)
    mains = sbfed.primaries(docs, now)
    if (len(mains) != 1 or clash or followed != mains[0] or book_load().get("main") != followed
            or not -300 <= now - int(docs[mains[0]]["ts"]) <= 1800
            or handover_state().get("pending") or (docs[mains[0]].get("handover") or {}).get("pending")):
        return ""
    return mains[0]


def refresh(cfg):
    # systemd can start the worker before the launch command returns. Wait
    # out that command, then re-read its decision under the same lock. Even
    # a late worker must finish publishing before a new attempt can begin.
    with sb.file_lock(STATE + ".lock", wait=20):
        _refresh(cfg)


def _refresh(cfg):
    """Recheck the destination locally, then only follow a single fresh signed primary claim."""
    name = target(cfg)
    now = int(time.time())
    rec = status(cfg, now)
    if not name or rec["state"] != "running" or not 0 <= now - rec["attempt"] < LIMIT:
        return
    boxes = sb.boxes(cfg)
    if sb.tailscale_ip4() != boxes[name] or sbfed.role(cfg, me=name) != "secondary":
        return _failed(cfg, rec, "Could not confirm this machine is the selected standby.")
    source = confirmed_main(boxes, name, now)
    if not source:
        return _failed(cfg, rec, "No single current main machine could be confirmed.")
    if rec.get("source") != source:
        rec.pop("saved", None)
        rec.pop("drill", None)
        rec.pop("notified", None)
    rec["source"] = source
    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid:
        return _failed(cfg, rec, "There is no site owner account to receive the history.")
    last = rec.get("drill") or {}
    due = rec.pop("rehearse", False) or not (last.get("ok") and type(last.get("capture")) is int and 0 <= now - last["capture"] < DRILL_INTERVAL)
    cmd = _owner_command(owner, "fetch", source, drill=due)
    # Leave systemd time to record the outcome even after a delayed launch.
    budget = min(FETCH_SECONDS + (VERIFY_SECONDS if due else 0),
                 _deadline(rec) - int(time.time()) - 120)
    if budget <= 0:
        return _failed(cfg, rec, "The standby worker started too late to check the history.")
    try:
        code = subprocess.run(cmd, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=budget).returncode
    except subprocess.TimeoutExpired:
        return _failed(cfg, rec, "The standby ran out of time while copying or checking the history.")
    except OSError:
        code = 1
    if code == sbt3standby.TRANSFER_TIMEOUT:
        return _failed(cfg, rec, "The history transfer exceeded 30 minutes. Check disk load and the connection between machines.")
    if code == sbt3standby.BUSY:
        rec.update(state="deferred", finished=int(time.time()),
                   error="The standby history is in use. Maintenance will retry in at least 20 minutes.")
        sb.write_json_durable(STATE, rec)
        return
    if code and not (due and code == sbt3standby.DRILL_FAILED):
        return _failed(cfg, rec, f"Could not fetch and verify the history from {source}. "
                       "Check the owner account's SSH link, available space and the source history.")
    rec.update(state="saved", saved=rec["attempt"], finished=int(time.time()))
    if due:
        rec["drill"] = {"capture": rec["saved"], "ok": code == 0}
    if code == sbt3standby.DRILL_FAILED:
        rec["error"] = "The transfer succeeded but the temporary restore failed. Check free space and disk health."
        sb.write_json_durable(STATE, rec)
        _notify(cfg, rec, int(time.time()))
    else:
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
        drill = rec.get("drill") or {}
        return {"source": source, "saved": saved, "t3": sb.t3_box_version(),
                **({"drill": {"ok": drill["ok"], "capture": drill["capture"]}} if drill else {}),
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
    result = {"saved": saved, "free_gb": free, "t3": version, "locked": item["locked"]}
    drill = item.get("drill")
    if (isinstance(drill, dict) and type(drill.get("capture")) is int and type(drill.get("ok")) is bool
            and 0 < drill["capture"] <= saved and now - drill["capture"] <= DRILL_INTERVAL + 3600 * sb.backup_every(cfg)):
        result["drill"] = {"capture": drill["capture"], "ok": drill["ok"]}
    return result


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
