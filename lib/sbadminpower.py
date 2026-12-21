"""Turning machines on and off (lib/sbpower.py; owner only, never on treehouse's own judgement)."""

import contextlib
import fcntl
import os
import subprocess
import sys
import threading
import time

import sbcommon as sb
import sbfed
import sbpower
from sbadmincore import FED_KEY, fed_me, running_all

POWER_FILE = os.path.join(sb.STATE_DIR, sbpower.POWER_REL)
POWER_NONCES = os.path.join(sb.STATE_DIR, sbpower.NONCES_REL)
_power_threads = {}  # path -> threading.Lock (flock alone doesn't keep this process's threads apart)


@contextlib.contextmanager
def power_lock(path):
    """Read-modify-write of power.json or the nonce file: one thread here and one process (fed-sync, the admin
    daemon) at a time, with flock on a lock file next to it."""
    lk = _power_threads.setdefault(path, threading.Lock())
    with lk, os.fdopen(sb.open_lock(path + ".lock"), "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def power_online(cfg, me):
    """Names in BOXES that are on now: this one, and the ones Tailscale sees online."""
    boxes = sb.boxes(cfg)
    st = sb.tailscale_status() or {}
    ips = {ip for p in (st.get("Peer") or {}).values() if p.get("Online") for ip in p.get("TailscaleIPs") or ()}
    return {n for n, ip in boxes.items() if n == me or ip in ips}


def power_hub(cfg, me):
    return me if sbfed.role(cfg) == "primary" and len(sb.boxes(cfg)) > 1 else ""


def power_note_hold(name, at, by):
    """Remember here that `name` was turned off on purpose (net-guard then doesn't wake it)."""
    with power_lock(POWER_FILE):
        d = sbpower.read_power(POWER_FILE)
        machines, holds = d.get("machines") or {}, d.get("holds") or {}
        holds[name] = {"at": int(at), "by": str(by)[:64]}
        sbpower.write_power(POWER_FILE, machines, holds)


def power_clear_hold(name, now=None):
    """The owner turns `name` on again: note when (`cleared`), so the rosters carry it to the other machines and
    their copies of the hold stop counting too."""
    with power_lock(POWER_FILE):
        d = sbpower.read_power(POWER_FILE)
        holds = d.get("holds") or {}
        if isinstance(holds.get(name), dict):
            holds[name] = dict(holds[name], cleared=int(time.time() if now is None else now))
            sbpower.write_power(POWER_FILE, d.get("machines") or {}, holds)


def power_ask(cfg, peer, op, args=None, by="", timeout=20, max_bytes=sbpower.MAX_BYTES):
    """Ask root on another machine (signed with this machine's roster key); its answer, or {ok: False, error}."""
    boxes = sb.boxes(cfg)
    me = fed_me(cfg)
    if peer not in boxes or peer == me:
        return {"ok": False, "error": f"{peer} isn't one of the other machines"}
    if not os.path.exists(FED_KEY):
        return {"ok": False, "error": "this machine isn't linked with the others yet"}
    doc = sbpower.make_request(op, me, peer, args, by)
    try:
        w = sbfed.wire(doc, FED_KEY, sbpower.NAMESPACE)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": f"couldn't sign the request: {e}"}
    res = sbpower.post(boxes[peer], cfg.get("WEB_PORT", "8090"), w, timeout=timeout,
                       **({"max_bytes": max_bytes} if max_bytes != sbpower.MAX_BYTES else {}))
    if not res.get("ok") and res.get("error"):
        res["error"] = f"{peer}: {res['error']}"
    return res


def power_status_here(cfg):
    """What runs here for every account, and anything a power-off would cut short."""
    try:
        accts = running_all(cfg).get("accounts") or []
    except Exception as e:  # noqa: BLE001 - the list is a courtesy; never block the answer on it
        print(f"power status: {e!r}", file=sys.stderr)
        accts = []
    return {"ok": True, "machine": fed_me(cfg), "accounts": sbpower.running_summary(accts),
            "busy": sbpower.busy_reasons(), "uptime": int(float(open("/proc/uptime").read().split()[0]))}


def power_off_here(cfg, by, force=False, asker=""):
    """Tell the others this machine is being turned off on purpose (so nobody wakes it), then power off in a few
    seconds, cleanly (systemd stops every service and account). Never reached without the owner's yes.
    asker: the machine that asked for this (it notes the hold itself once this answers). With other machines on and
    none of them told, it refuses (their net-guard would wake it within minutes) unless force."""
    me, now = fed_me(cfg), time.time()
    power_note_hold(me, now, by)
    told = [asker] if asker else []
    others = sorted(power_online(cfg, me) - {me, asker})
    for peer in others:
        r = power_ask(cfg, peer, "hold", {"box": me, "at": int(now)}, by, timeout=5)
        if r.get("ok"):
            told.append(peer)
    if others and not told and not force:
        power_clear_hold(me)
        return {"ok": False, "unconfirmed": True, "box": me, "told": [],
                "error": f"{me} was not turned off: {', '.join(others)} {'is' if len(others) == 1 else 'are'} on, but "
                         f"none could be told to leave it off, so {'it' if len(others) == 1 else 'they'} would turn "
                         f"it on again within minutes. Try again in a minute, or turn it off anyway."}
    sb.log_event("power_off", by, box=me)
    r = subprocess.run(["systemd-run", "--quiet", f"--on-active={sbpower.OFF_DELAY_S}", "--unit",
                        f"sharedbox-power-off-{int(now)}", "--description", f"treehouse: turned off by {by}",
                        "systemctl", "poweroff"], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        power_clear_hold(me)
        return {"ok": False, "error": f"{me} couldn't schedule turning off: {(r.stderr or r.stdout).strip()[-200:]}"}
    msg = f"{me} turns off in about {sbpower.OFF_DELAY_S} seconds."
    if told:
        msg += f" {', '.join(told)} {'knows' if len(told) == 1 else 'know'} to leave it off."
    elif others:
        msg += " None of the machines that are on could be told, so they may turn it on again."
    return {"ok": True, "message": msg, "told": told}


def power_wake_here(cfg, args):
    """Send a magic packet on this machine's LAN (asked by another machine that isn't on that LAN)."""
    macs = [m for m in (args.get("macs") or [])[:8] if isinstance(m, str) and sbpower.MAC_RE.fullmatch(m)]
    brd = str(args.get("brd") or "")
    if not macs or brd not in {x["brd"] for x in sbpower.lan_nets()}:
        return {"ok": False, "error": f"{fed_me(cfg)} isn't on that network"}
    sbpower.send_magic(macs, brd)
    return {"ok": True, "message": f"{fed_me(cfg)} sent the wake signal."}


def power_action(cfg, by, req):
    """The owner's Turn on / Turn off (dashboard) and `box wake|shutdown|power` (admin drop). op: list | status |
    off | wake; box: a name in BOXES."""
    op, box = str(req.get("op") or ""), str(req.get("box") or "").lower()
    boxes = sb.boxes(cfg)
    me = fed_me(cfg)
    if me not in boxes:
        boxes = dict(boxes, **{me: sb.tailscale_ip4() or ""})
    data = sbpower.read_power(POWER_FILE)
    machines, holds = data.get("machines") or {}, data.get("holds") or {}
    machines.setdefault(me, dict(sbpower.clean_report(sbpower.self_report()), role=sbfed.role(cfg), ts=int(time.time())))
    online = power_online(cfg, me)
    hub = power_hub(cfg, me) or next((n for n, m in machines.items() if m.get("role") == "primary"), "")
    if op == "list":
        rows = sbpower.overview({n: machines.get(n, {}) for n in boxes}, holds, online, me, hub)
        return {"ok": True, "machines": rows, "here": me}
    if box not in boxes:
        return {"ok": False, "error": f"{box or 'That'} isn't one of your machines ({', '.join(boxes)})."}
    if op == "status":
        res = power_status_here(cfg) if box == me else \
            (power_ask(cfg, box, "status", by=by) if box in online else {"ok": False, "error": f"{box} is off."})
        if res.get("ok"):
            res["warnings"] = sbpower.off_warnings(box, machines, online, me, hub)
        return res
    if op == "off":
        if box == me:
            return power_off_here(cfg, by, force=bool(req.get("force")))
        if box not in online:
            return {"ok": False, "error": f"{box} is already off (or not reachable)."}
        res = power_ask(cfg, box, "off", by=by)
        if res.get("ok"):
            power_note_hold(box, time.time(), by)
            sb.log_event("power_off", by, box=box)
            res.setdefault("told", [me])
        return res
    if op == "wake":
        if box == me:
            return {"ok": True, "message": f"{box} is on: it's this machine."}
        power_clear_hold(box)  # turned on by hand: net-guard may wake it again if it drops off
        if box in online:
            return {"ok": True, "message": f"{box} is already on.", "online": True}
        rep = machines.get(box)
        macs, why = sbpower.wake_target(rep)
        if not macs:
            return {"ok": False, "error": f"{box} can't be turned on over the network: {why}."}
        note = f" It may not work: {why}." if why else ""
        for s in sbpower.senders(box, machines, online, me):
            brd = sbpower.lan_brd(machines.get(s), rep)
            if s == me:
                try:
                    sbpower.send_magic(macs, brd)
                except OSError as e:
                    return {"ok": False, "error": f"couldn't send the wake signal: {e.strerror or e}"}
                sb.log_event("power_on", by, box=box, via=me)
                return {"ok": True, "message": f"Sent {box} the wake signal from {me}.{note}", "via": me}
            r = power_ask(cfg, s, "wake", {"macs": macs, "brd": brd}, by)
            if r.get("ok"):
                sb.log_event("power_on", by, box=box, via=s)
                return {"ok": True, "message": f"Sent {box} the wake signal from {s}.{note}", "via": s}
        return {"ok": False, "error": f"No machine that's on shares a network with {box}, so nothing can send it the "
                                      "wake signal. Its power button still works."}
    return {"ok": False, "error": "unknown request"}
