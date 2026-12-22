"""Turning the owner's machines on and off from another one: the dashboard's Turn on / Turn off, `box wake NAME`,
`box shutdown NAME`. Only on the owner's click or command: treehouse never powers a machine off by itself.

How a machine is turned on: Wake-on-LAN. A "magic packet" (6 x 0xff, then the wired network card's address 16
times) sent as a broadcast on the LAN makes a switched-off machine start, when its BIOS allows it (sharedbox-tune
sets that where Linux can reach the BIOS) and its wired port has Wake-on-LAN on (net-guard sets it at every boot).
It has to come from a machine on the same LAN, and it can't cross Tailscale. Wi-Fi can't wake a machine.

What each machine knows about the others (power.json, under STATE_DIR, 0644, written by root's fed-sync):
  machines: {name: {wired: [{iface, mac, carrier}], lan: [{iface, net, brd}], role, ts}}
            each machine reports its own wired ports and LAN in its signed roster (lib/sbfed.py) every 5 minutes;
            the others keep the last report after it goes off, which is exactly when it's needed
  holds:    {name: {at, by, cleared?}}  turned off on purpose: net-guard's automatic wake (a machine that drops off
            gets a magic packet every 5 minutes) leaves it alone. Turning it on again by hand sets `cleared`, which
            travels to the other machines in the rosters like the hold did. Either ends for good once that machine
            publishes a roster newer than both (it came back on).

Root on one machine asks root on another (status / off / wake / hold) with a request signed by its roster key
(ssh-keygen -Y, namespace treehouse-power), POSTed to the other's sharedbox-web at /api/peer/power, which hands it
to sharedbox-admin to verify: signer = the machine the request says it's from, the sender's address is that
machine's BOXES address, addressed to this machine, at most SKEW seconds old, nonce never seen before.

Pure logic plus small I/O helpers that take their paths explicitly, so it's unit-testable. Stdlib only.
"""

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request

NAMESPACE = "treehouse-power"
POWER_REL = "fed/power.json"           # under STATE_DIR, 0644: machines' wake addresses and holds
NONCES_REL = "fed/power-nonces.json"   # under STATE_DIR, root 0600: requests already handled (no replays)
SKEW = 120                             # a request older (or newer) than this is refused
OPS = ("status", "off", "wake", "hold", "main-check", "take-main",  # main-check, take-main: sbfed hand-over
       "record",  # this machine's full record (lib/sbrecord.py): only for root on another machine
       "backup",  # automatic backups (lib/sbbackupauto.py): room here, keeping that machine's backups, its password
       "restart", "alert", "recovery-status", "maintenance")  # remote recovery (sharedbox-recovery peer-op)
OFF_DELAY_S = 15                       # the machine powers off this long after saying yes, so the answer gets out
HOLD_MAX_DAYS = 90
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
MAX_BYTES = 64 << 10
class _DirectOpener:
    """urllib straight to the tailnet, never a proxy. Built at the first request, not at import: building it loads
    the TLS CA bundle (~12 ms of CPU), which every per-minute timer that only imports this module paid on each run."""
    _opener = None

    def open(self, *args, **kwargs):
        if _DirectOpener._opener is None:
            _DirectOpener._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return _DirectOpener._opener.open(*args, **kwargs)


_OPENER = _DirectOpener()


# ---------- what this machine reports about itself ----------

def wired_ports(sys_net="/sys/class/net"):
    """[{iface, mac, carrier}] for physical wired ports (backed by a device, not Wi-Fi)."""
    out = []
    try:
        names = sorted(os.listdir(sys_net))
    except OSError:
        return out
    for n in names:
        d = os.path.join(sys_net, n)
        if not os.path.exists(os.path.join(d, "device")) or os.path.isdir(os.path.join(d, "wireless")) \
                or not n.startswith(("en", "eth")):
            continue
        mac = _read(os.path.join(d, "address")).lower()
        if MAC_RE.fullmatch(mac) and mac != "00:00:00:00:00:00":
            out.append({"iface": n, "mac": mac, "carrier": _read(os.path.join(d, "carrier")) == "1"})
    return out


def lan_nets(ip_json=None):
    """[{iface, net, brd}] of this machine's IPv4 LANs (wired or Wi-Fi; not loopback, Tailscale or containers).
    ip_json: `ip -j -4 addr show` output (read when None)."""
    if ip_json is None:
        try:
            ip_json = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True,
                                     timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return []
    try:
        data = json.loads(ip_json or "[]")
    except ValueError:
        return []
    out = []
    for link in data if isinstance(data, list) else []:
        n = str(link.get("ifname") or "")
        if not n or n == "lo" or n.startswith(("tailscale", "docker", "br-", "veth", "virbr", "zt", "wg")):
            continue
        for a in link.get("addr_info") or []:
            try:
                iface = ipaddress.ip_interface(f"{a.get('local')}/{a.get('prefixlen')}")
            except ValueError:
                continue
            if iface.version != 4 or iface.network.prefixlen >= 31 or not iface.ip.is_private:
                continue
            out.append({"iface": n, "net": str(iface.network), "brd": str(iface.network.broadcast_address)})
    return out


def self_report(sys_net="/sys/class/net", ip_json=None):
    """This machine's entry for its roster: wired ports and LANs."""
    return {"wired": wired_ports(sys_net), "lan": lan_nets(ip_json)}


def clean_report(p):
    """A peer's report with only well-formed fields (it came from a signed roster, but stay strict)."""
    if not isinstance(p, dict):
        return None
    wired = [{"iface": str(w.get("iface"))[:16], "mac": str(w.get("mac")).lower(), "carrier": bool(w.get("carrier"))}
             for w in (p.get("wired") or [])[:8]
             if isinstance(w, dict) and MAC_RE.fullmatch(str(w.get("mac") or "").lower())]
    lan = []
    for x in (p.get("lan") or [])[:8]:
        try:
            net = ipaddress.ip_network(str(x.get("net")), strict=True)
            brd = ipaddress.ip_address(str(x.get("brd")))
        except (ValueError, AttributeError):
            continue
        if net.version == 4 and brd == net.broadcast_address:
            lan.append({"iface": str(x.get("iface"))[:16], "net": str(net), "brd": str(brd)})
    return {"wired": wired, "lan": lan}


# ---------- what every machine knows (power.json) ----------

def merge_machines(me, my_report, my_role, now, docs):
    """{name: report + role + ts} from this machine's own report and the peers' last good rosters (docs:
    {peer: roster}). A peer that is off keeps its last report."""
    out = {}
    for name, doc in (docs or {}).items():
        rep = clean_report((doc or {}).get("power"))
        if rep is not None and NAME_RE.fullmatch(name):
            out[name] = dict(rep, role=doc.get("role") or "", ts=int(doc.get("ts") or 0))
    if my_report is not None:
        out[me] = dict(clean_report(my_report), role=my_role, ts=int(now))
    return out


def _hold_times(h):
    try:
        return float(h.get("at") or 0), float(h.get("cleared") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0, 0.0


def hold_kept(holds, machines, name, now=None):
    """A hold (or the note that the owner turned the machine on again) still means something: newer than that
    machine's newest roster (less SKEW: a roster it published in the seconds before it went off, or a clock a little
    ahead, doesn't end it), or that newest roster itself still carries the hold ("self": the machine was told and
    went off with it), and not older than HOLD_MAX_DAYS."""
    h = (holds or {}).get(name)
    if not isinstance(h, dict):
        return False
    at, cleared = _hold_times(h)
    now = time.time() if now is None else now
    if now - max(at, cleared) > HOLD_MAX_DAYS * 86400:
        return False
    if h.get("self") and at > cleared:
        return True
    return max(at, cleared) > float(((machines or {}).get(name) or {}).get("ts") or 0) - SKEW


def hold_active(holds, machines, name, now=None):
    """Turned off on purpose and not back on since: the hold is kept (hold_kept), and the owner hasn't asked to
    turn it on since (cleared)."""
    if not hold_kept(holds, machines, name, now):
        return False
    at, cleared = _hold_times(holds[name])
    return at > cleared


def merge_holds(mine, theirs, machines, now=None, own=None):
    """Holds from this machine and the peers' rosters: per machine the newest event (turned off, or turned on
    again: `cleared`) wins; ones that machine's own newer roster ended are dropped. Times are capped at now + SKEW
    (a peer's clock far ahead must not make its hold win, or last, forever). own: {machine: the holds in that
    machine's own latest roster}; a hold the machine itself still carries, un-cleared, is marked "self"."""
    now = time.time() if now is None else now
    cap = now + SKEW
    out = {}
    for src in [mine or {}] + list(theirs or []):
        for name, h in (src or {}).items():
            if not (isinstance(h, dict) and NAME_RE.fullmatch(str(name))):
                continue
            at, cleared = (min(t, cap) for t in _hold_times(h))
            if max(at, cleared) > max(_hold_times(out.get(name) or {})):
                out[name] = {"at": int(at), "by": str(h.get("by") or "")[:64],
                             **({"cleared": int(cleared)} if cleared else {})}
    for name, h in out.items():
        mh = ((own or {}).get(name) or {}).get(name)
        if isinstance(mh, dict):
            m_at, m_cleared = (min(t, cap) for t in _hold_times(mh))
            at, cleared = _hold_times(h)
            if at > cleared and m_at > m_cleared and int(m_at) >= int(at):
                h["self"] = True
    return {n: h for n, h in out.items() if hold_kept(out, machines, n, now)}


def boot_time(stat="/proc/stat"):
    """When this machine started (epoch seconds), or 0."""
    try:
        with open(stat) as f:
            return next((int(ln.split()[1]) for ln in f if ln.startswith("btime ")), 0)
    except (OSError, ValueError, IndexError):
        return 0


def end_own_hold(holds, me, booted, now):
    """On the held machine itself, once it has started again after the hold: its own hold is over (it came back by
    its power button, a power cut's last-state, or a wake), so it is marked cleared and its rosters say so.
    Returns the new holds, or None when nothing changed."""
    h = (holds or {}).get(me)
    if not isinstance(h, dict):
        return None
    at, cleared = _hold_times(h)
    if at > cleared and at < booted:
        return dict(holds, **{me: {"at": int(at), "by": str(h.get("by") or "")[:64], "cleared": int(now)}})
    return None


def read_power(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_power(path, machines, holds):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump({"v": 1, "machines": machines, "holds": holds}, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ---------- who can wake whom ----------

def wake_target(rep):
    """(macs to wake, why not) for one machine's report. Wakes need a wired port; a port with no cable at the last
    report (the machine was on Wi-Fi) is still tried, but the reason says it likely won't work."""
    wired = (rep or {}).get("wired") or []
    if not wired:
        return [], "it has no wired network port it reported (Wi-Fi can't turn a machine on)"
    macs = [w["mac"] for w in wired]
    if not any(w.get("carrier") for w in wired):
        return macs, "it was on Wi-Fi, with no cable in its wired port (Wi-Fi can't turn a machine on)"
    return macs, ""


def shares_lan(a, b):
    """True when two reports have a LAN in common (the magic packet is a LAN broadcast)."""
    na = {x["net"] for x in (a or {}).get("lan") or []}
    return any(x["net"] in na for x in (b or {}).get("lan") or [])


def senders(target, machines, online, here):
    """Machines that can send target's magic packet now: online and on one of its LANs; here first."""
    rep = machines.get(target) or {}
    out = [n for n in sorted(machines) if n != target and n in online and shares_lan(machines[n], rep)]
    return sorted(out, key=lambda n: n != here)


def lan_brd(rep, other):
    """The broadcast address of a LAN `rep` (the sender) shares with `other` (the target), or ""."""
    nets = {x["net"] for x in (other or {}).get("lan") or []}
    return next((x["brd"] for x in (rep or {}).get("lan") or [] if x["net"] in nets), "")


def is_hub(machines, name, hub=""):
    return name == hub or ((machines.get(name) or {}).get("role") == "primary")


def off_warnings(target, machines, online, here, hub=""):
    """Plain sentences the owner reads before a machine is turned off."""
    out = []
    if is_hub(machines, target, hub):
        out.append(f"{target} is the main machine: the public dashboard, sign-ups and invites stop while it's off, "
                   "and with them its Turn on buttons. Turn it on again with its power button, or ask an agent on "
                   f"another machine to run `box wake {target}`.")
    macs, why = wake_target(machines.get(target))
    if not macs:
        out.append(f"{target} can't be turned on over the network: {why}. Only its power button brings it back.")
    elif why:
        out.append(f"{target} probably can't be turned on over the network: {why}.")
    left = set(online) - {target}

    def out_of_reach(on):
        return {n for n in set(machines) - set(on)
                if not any(shares_lan(machines[m], machines[n]) for m in on if m in machines)}
    # only what this turn-off changes: a machine that was already out of reach isn't news
    stranded = sorted(out_of_reach(left) - out_of_reach(online))
    if not left:
        out.append(f"{target} is the last machine on: after this nothing can turn the machines on over the network, "
                   "only their power buttons.")
    elif stranded and (stranded != [target] or macs):
        out.append("After this, no machine that's on shares a network with " + ", ".join(stranded)
                   + ", so only a power button can turn " + ("it" if len(stranded) == 1 else "them") + " on.")
    if target == here:
        out.append("It's the machine you're using now.")
    return out


def overview(machines, holds, online, here, hub=""):
    """[{name, online, here, hub, held, can_wake, wake_why, senders}] for `box power` and the dashboard."""
    out = []
    for n in sorted(machines):
        macs, why = wake_target(machines[n])
        snd = senders(n, machines, online, here)
        out.append({"name": n, "online": n in online, "here": n == here, "hub": is_hub(machines, n, hub),
                    "held": hold_active(holds, machines, n), "can_wake": bool(macs) and not why,
                    "wake_why": why, "senders": snd})
    return out


# ---------- the magic packet ----------

def magic_packet(mac):
    raw = bytes.fromhex(str(mac).replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError(f"not a network card address: {mac}")
    return b"\xff" * 6 + raw * 16


def send_magic(macs, brd, sock_factory=None):
    """Send the magic packet for each address to the LAN broadcast (ports 9 and 7, plus 255.255.255.255).
    Any account can do this: it's a plain UDP broadcast."""
    sent = 0
    mk = sock_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
    with mk() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for mac in macs:
            pkt = magic_packet(mac)
            for dst in dict.fromkeys([brd, "255.255.255.255"]):
                if not dst:
                    continue
                for port in (9, 7):
                    s.sendto(pkt, (dst, port))
                    sent += 1
    return sent


# ---------- requests between machines (root to root) ----------

def make_request(op, frm, to, args=None, by="", now=None):
    return {"v": 1, "kind": "power", "op": op, "from": frm, "to": to, "by": str(by or "")[:64],
            "ts": int(time.time() if now is None else now), "nonce": secrets.token_hex(16), "args": args or {}}


def check_request(doc, me, boxes, now, seen, client_ip=""):
    """(ok, why). seen: {nonce: ts} already handled here. client_ip: who sent it (must be its BOXES address; an
    unknown address is refused)."""
    if not isinstance(doc, dict) or doc.get("v") != 1 or doc.get("kind") != "power":
        return False, "not a power request"
    if doc.get("op") not in OPS:
        return False, "unknown request"
    frm = doc.get("from")
    if frm not in boxes or frm == me:
        return False, "not from one of the other machines"
    if not client_ip or client_ip.removeprefix("::ffff:") not in (boxes[frm], "127.0.0.1", "::1"):
        return False, f"sent from an address that isn't {frm}'s"
    if doc.get("to") != me:
        return False, "meant for another machine"
    ts = doc.get("ts")
    if not isinstance(ts, int) or abs(now - ts) > SKEW:
        return False, "too old or from the future (clock?)"
    n = doc.get("nonce")
    if not isinstance(n, str) or not re.fullmatch(r"[0-9a-f]{32}", n) or n in (seen or {}):
        return False, "already handled (replay?)"
    if not isinstance(doc.get("args"), dict):
        return False, "bad request"
    return True, ""


def prune_nonces(seen, now):
    return {n: t for n, t in (seen or {}).items() if now - float(t or 0) <= 2 * SKEW}


def post(ip, port, wire, timeout=20, max_bytes=MAX_BYTES):
    """POST a signed request ({doc, sig}) to a peer; its answer as a dict ({ok: False, error} if none)."""
    body = json.dumps(wire).encode()
    req = urllib.request.Request(f"http://{ip}:{port}/api/peer/power", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            body = r.read(max_bytes + 1)
        if len(body) > max_bytes:
            return {"ok": False, "error": "its answer is too big"}
        out = json.loads(body)
        return out if isinstance(out, dict) else {"ok": False, "error": "a strange answer"}
    except urllib.error.HTTPError as ex:
        ex.close()
        return {"ok": False, "error": {404: "it needs a treehouse update first",
                                       403: "it doesn't list this machine as one of yours"}.get(ex.code,
                                                                                               f"error {ex.code}")}
    except Exception:  # noqa: BLE001 - refused, timeout, bad JSON
        return {"ok": False, "error": "it doesn't answer"}


# ---------- what runs there (for the confirmation before turning a machine off) ----------

def running_summary(accounts, limit=12):
    """running_all()'s accounts -> [{user, mem, items: [{kind, name, detail}]}], busiest first, empty ones dropped."""
    out = []
    for a in accounts or []:
        items = [{"kind": str(i.get("kind") or ""), "name": str(i.get("name") or "")[:80],
                  "detail": str(i.get("detail") or "")[:120]} for i in (a.get("items") or [])]
        if items:
            out.append({"user": str(a.get("user") or "?")[:32], "mem": int(a.get("mem") or 0), "items": items[:limit],
                        "more": max(0, len(items) - limit)})
    return sorted(out, key=lambda a: -a["mem"])


APT_CHANGING = {"install", "reinstall", "upgrade", "dist-upgrade", "full-upgrade", "remove", "purge", "autoremove",
                "autopurge", "build-dep", "satisfy", "dselect-upgrade"}
UNATTENDED_RUN = re.compile(r"(^|/)unattended-upgrade$")


def package_run(comm, argv):
    """A process that is changing packages right now. Idle waiters are not: Ubuntu keeps
    unattended-upgrade-shutdown --wait-for-signal running all the time, only to finish an upgrade at shutdown."""
    if comm == "dpkg" or comm == "pacman":
        return True
    if comm == "unattended-upgr":   # comm is cut to 15 characters: tell the two programs apart by the command line
        return any(UNATTENDED_RUN.search(a) for a in argv)
    if comm in ("apt", "apt-get"):
        return any(a in APT_CHANGING for a in argv[1:])
    return False


def busy_reasons(proc="/proc"):
    """What would be hurt by a power-off right now that isn't anyone's server: a package install in progress."""
    out = []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for p in pids:
        comm = _read(os.path.join(proc, p, "comm"))
        if comm not in ("dpkg", "apt", "apt-get", "unattended-upgr", "pacman"):
            continue
        try:
            with open(os.path.join(proc, p, "cmdline"), "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            argv = []
        if package_run(comm, argv) and "a package install" not in out:
            out.append("a package install")
    return out


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""
