"""Remote recovery: the pure parts (parsing, decisions, generated text), so they can be unit-tested without root.

The root program is lib/sharedbox-recovery; the design and failure model are in docs/recovery.md.
"""

import datetime
import ipaddress
import json
import os
import re
import time

REFUSE = 75   # exit code of a gate or check that decided "not now" (EX_TEMPFAIL); 2 is argparse's usage error
STAGES = {1: "normal", 2: "safe", 3: "previous", 4: "rescue", 5: "initrd"}


def stage_of(cmdline):
    m = re.search(r"(?:^|\s)treehouse\.stage=(\d)(?:\s|$)", cmdline or "")
    return int(m.group(1)) if m else 1


# ---------------------------------------------------------------- after a boot


# ---------------------------------------------------------------- restarts one at a time

def stagger_slot(boxes, me):
    """This machine's place in the restart order (BOXES order): 0 for the first."""
    names = list(boxes)
    return names.index(me) if me in names else 0


def restart_verdict(me, peers, now, alert_after_s, hold_max_s=6 * 3600):
    """May this machine restart now? peers: {name: {"online": bool, "back_by": the "back by" time of a restart it
    announced and hasn't reported back from (0: none), "off_on_purpose": bool}}. -> ("go"|"wait"|"stop", reason).
      wait: another machine announced a restart and isn't back: before its "back by" time, and after it while it's
            still offline and not yet overdue (two machines must never be down at once)
      stop: another machine is still offline alert_after_s past its "back by" time: it didn't come back (don't take
            a second one down; the owner is told)
    An announcement counts for at most hold_max_s past its "back by" time: a machine that never came back doesn't
    hold the others' restarts (and their security updates) forever."""
    stop = wait = ""
    for name, p in sorted(peers.items()):
        if name == me or p.get("off_on_purpose"):
            continue
        back_by = int(p.get("back_by") or 0)
        if not back_by or now >= back_by + hold_max_s:
            continue
        online = bool(p.get("online"))
        if online and now >= back_by:
            continue  # it's back (its own "back" message may not have arrived)
        if not online and now >= back_by + alert_after_s:
            stop = stop or f"{name} didn't come back from its restart"
        else:
            wait = wait or f"{name} is restarting"
    if stop:
        return "stop", stop
    if wait:
        return "wait", wait
    return "go", ""


ANNOUNCE_WINDOW_S = 90   # two "back by" announcements this close together crossed each other on the way


def announce_clash(me, order, announced, my_ts, quiet=(), window_s=ANNOUNCE_WINDOW_S):
    """Two machines announced their restarts at about the same time (each checked before the other's message
    arrived): the one later in BOXES order gives way. announced: PEERS_JSON ({peer: {ts, back_by, back_ts}}).
    -> the earlier machine this one gives way to, or ""."""
    for p in order[:order.index(me)] if me in order else []:
        a = announced.get(p) or {}
        if p in quiet or not a.get("back_by") or a.get("back_ts"):
            continue
        if abs(int(a.get("ts") or 0) - int(my_ts)) <= window_s:
            return p
    return ""


UPDATE_SETTLE_S = 10 * 60   # the machine before must have run the new version this long, healthy
UPDATE_FIRST_WAIT_S = 30 * 60  # how long to wait for the machine before to start its nightly update at all
UPDATE_RUNNING_MAX_S = 12 * 3600  # an update "running" longer than this was cut off (a crash), on an earlier night
UPDATE_LAST_SEEN_S = 3 * 3600  # a machine off for longer than this when the wait starts was off before tonight's updates


def iso_ts(s):
    """Seconds since 1970 of "2026-01-02T03:04:05.6Z" (Tailscale's LastSeen); 0 when unknown (year 1 means never)."""
    try:
        t = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
        return t if t > 0 else 0
    except (ValueError, OverflowError):
        return 0


def same_commit(a, b):
    """Two commits of which either may be shortened (a machine's own version is 7 characters, `target` 12)."""
    a, b = str(a or ""), str(b or "")
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def update_broke(peer, target):
    """A machine (its recovery-status answer) had to undo `target`, couldn't start it, or was itself stopped by one
    that did: why, or ''."""
    upd = peer.get("update") or {}
    if same_commit(upd.get("start_failed"), target):
        return "it couldn't start this version and came back on the one before"
    if same_commit(upd.get("broke"), target) or \
            upd.get("state") == "rolled_back" and same_commit(upd.get("target"), target):
        return "it had to undo this update"
    if same_commit((peer.get("held") or {}).get("target"), target):
        return "a machine before it had to undo this update"
    return ""


def silent_verdict(waited, state, since):
    """A machine before this one that doesn't answer. waited: this one already waited for it with this update, tonight
    or on an earlier night (UPDATE_ROUND_JSON), so the update may be why; state: what Tailscale says about it ({"online", "last_seen"}), None when it isn't on the tailnet any more.
    -> "skip" only for a machine that was off before tonight's updates; "wait" for every other silence."""
    if waited:
        return "wait"
    if state is None:
        return "skip"
    last = state.get("last_seen") or 0
    return "skip" if not state.get("online") and last and last < since - UPDATE_LAST_SEEN_S else "wait"


def update_verdict(peer, target, now, since, first_wait_s=UPDATE_FIRST_WAIT_S, settle_s=UPDATE_SETTLE_S):
    """The nightly treehouse update: may this machine install `target` now? peer: the recovery-status answer of a
    machine before it that takes the same updates; since: when this machine's gate started.
    -> ("go"|"wait"|"stop", reason). A machine that is installing this update right now (or settling on it, or
    waiting for its own turn) is waited for; one that failed for its own reasons, can't fast-forward or isn't updating
    tonight never holds the others. One that had to undo this update, or was stopped by such a machine, stops them,
    unless it is trying the same update again right now."""
    upd = peer.get("update") or {}
    t = str(target or "")[:12]
    if upd.get("state") == "running" and same_commit(upd.get("target"), t) and \
            now - int(upd.get("started") or 0) < UPDATE_RUNNING_MAX_S:
        return "wait", "it is installing this update"
    broke = update_broke(peer, t)
    if broke:
        return "stop", broke
    if same_commit(upd.get("commit"), t):
        if now - int(upd.get("finished") or 0) >= settle_s:
            return "go", ""
        return "wait", "it installed this update minutes ago"
    gate = peer.get("gate") or {}
    if same_commit(gate.get("target"), t) and now - int(gate.get("since") or 0) < 4 * 3600:
        return "wait", "it is waiting for its own turn to install this update"
    last = max(int(upd.get(k) or 0) for k in ("checked", "started", "finished"))
    if last >= since - 3600:
        return "go", ""  # its nightly update ran tonight and isn't installing this: nothing to wait for
    if now - since < first_wait_s:
        return "wait", "its nightly update hasn't started yet"
    return "go", ""


# ---------------------------------------------------------------- what waits for the owner
# One record per machine of everything that keeps an update or a restart from happening, night after night. The main
# machine reads every machine's and tells the owner once for all of them (waiting_message).

WAIT_NIGHTS = 3            # the owner hears of something that waited this many nights
WAIT_AGAIN_S = 7 * 86400   # and of anything that still waits at most this often
WAIT_OVER_S = 8 * 86400    # not noted again for this long: it is over (planned restarts come twice a week)


def round_path(state_dir):
    """This update so far, kept over the nights until it runs here or a newer one comes: {"target", "waited": the machines
    that take it before this one, "held": one of them broke}."""
    return os.path.join(state_dir, "recovery", "update-round.json")


def waits_path(state_dir):
    return os.path.join(state_dir, "recovery", "waiting.json")


def read_waits(state_dir, boot=0, now=None):
    """{"restart"|"update"|"start": {"since", "last", "nights", "night", "why", "fix"}}. A restart that happened since (boot: when
    this machine started) isn't waited for any more."""
    try:
        with open(waits_path(state_dir)) as f:
            d = json.load(f)
        now = time.time() if now is None else now
        return {k: v for k, v in d.items() if v["last"] > now - WAIT_OVER_S and not (k == "restart" and v["since"] < boot)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def note_wait(state_dir, what, why, fix, now, boot=0):
    """`what` didn't happen tonight. why: a sentence's end ("oakbox can't restart: WHY"); fix: the one thing to do. The
    nights add up whatever the reason and whichever version waits; the last reason is kept."""
    d = read_waits(state_dir, boot, now)
    night = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    w = d.get(what) or {"since": int(now), "nights": 0, "night": ""}
    d[what] = {**w, "nights": w["nights"] + (w["night"] != night), "night": night, "last": int(now), "why": why[:300], "fix": fix[:300]}
    save_waits(state_dir, d)


def clear_wait(state_dir, what):
    d = read_waits(state_dir)
    if d.pop(what, None):
        save_waits(state_dir, d)


def save_waits(state_dir, d):
    path = waits_path(state_dir)
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(d, f)
    os.replace(path + ".tmp", path)


WAIT_TEXT = {"restart": "couldn't restart", "update": "couldn't install the newest version",
             "start": "couldn't start its new version and runs the one before"}


def waiting_message(waits):
    """(title, text) of the one message about every machine ({name: read_waits}), or None when nothing waited long
    enough. Machines that wait for the same reason share a line."""
    lines, names = {}, set()
    for name in sorted(waits):
        for what, w in sorted((waits[name] or {}).items()):
            if what in WAIT_TEXT and isinstance(w, dict) and int(w.get("nights") or 0) >= WAIT_NIGHTS:
                lines.setdefault((what, str(w.get("why") or ""), str(w.get("fix") or "")), []).append((name, int(w["nights"])))
                names.add(name)
    if not lines:
        return None
    out = [f"{' and '.join(n for n, _ in who)} {WAIT_TEXT[what]} for {max(k for _, k in who)} nights: {why}. {fix}"
           for (what, why, fix), who in lines.items()]
    title = f"{', '.join(sorted(names))}: an update or restart is waiting"
    return title, "\n\n".join(out) + "\n\nNothing is urgent: every machine works and keeps trying at night. This comes at most " \
        "once a week."


# ---------------------------------------------------------------- planned maintenance

MAINT_DEFAULT_H = 24          # a mark without --hours lasts this long
MAINT_MAX_H = 14 * 24         # and none lasts longer (a forgotten mark must not silence a machine for good)
MAINT_SETTLE_S = 20 * 60      # back online (and up) this long after the work: the mark is over
MAINT_OFF_S = 5 * 60          # offline at least this long counts as "went away for the work" (not a flap)
SKEW_S = 300                  # clocks a little apart


def clean_mark(d, now=None):
    """A maintenance mark as a machine announces it ({at, until, why, cleared, fixed, by, who}), checked: times are
    whole numbers, a mark (or its end) set more than SKEW_S in the future is ignored (clamping it would move it along
    with the clock and keep it on for good), it lasts at most MAINT_MAX_H, the reason is short plain text. fixed: its
    length was given (--hours): it ends only then, or when turned off. by: the machine that set it (itself, or
    another one for a machine that can't announce it, e.g. one being reinstalled); who: the person. None when there's
    nothing usable."""
    if not isinstance(d, dict):
        return None
    now = time.time() if now is None else now
    try:
        at = int(d.get("at") or 0)
        until = int(d.get("until") or 0)
        cleared = int(d.get("cleared") or 0)
        if at <= 0 and cleared <= 0 or at > now + SKEW_S or cleared > now + 2 * SKEW_S:
            return None
        until = min(until, at + MAINT_MAX_H * 3600) if at > 0 else 0
        why = re.sub(r"[\x00-\x1f\x7f]", " ", str(d.get("why") or ""))[:200]
        by = str(d.get("by") or "")
        who = re.sub(r"[^A-Za-z0-9_.-]", "", str(d.get("who") or ""))[:32]
    except (TypeError, ValueError, OverflowError):
        return None
    return {"at": at, "until": until, "why": why, **({"cleared": cleared} if cleared else {}),
            **({"fixed": True} if d.get("fixed") is True else {}),
            **({"by": by} if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", by) else {}), **({"who": who} if who else {})}


def clearing(mark, now):
    """The record that ends a mark everywhere, whichever machine set it: the newest event wins, so it is later than
    the mark itself."""
    return dict(mark, cleared=int(max(now, mark.get("at", 0), mark.get("cleared", 0)) + 1))


def mark_expired(mark, now, keep_s=3600):
    """Past its end time (and a margin so every copy of it has run out too): safe to forget."""
    return bool(mark) and now > max(mark.get("until", 0), mark.get("cleared", 0)) + keep_s


def outage_start(offline_since, mark, now):
    """When an outage counts from: a machine still offline when its maintenance mark ended (it ran out, or was turned
    off) gets the normal grace from that moment, not an alert at once."""
    if not mark or mark_active(mark, now):
        return offline_since
    end = mark.get("cleared") or mark.get("until") or 0
    return max(offline_since, end) if end <= now else offline_since


def mark_active(mark, now=None):
    """The mark says "planned work on this machine right now": set, not cleared since, not run out."""
    if not mark:
        return False
    now = time.time() if now is None else now
    return mark.get("at", 0) > mark.get("cleared", 0) and now < mark.get("until", 0)


def fleet_marks(bx, name, docs, direct, mine, own, now):
    """Resolve maintenance for recovery and failover from the same signed records and local changes."""
    out = {}
    for peer in bx:
        doc = docs.get(peer) if isinstance(docs.get(peer), dict) else {}
        cands = [direct.get(peer), doc.get("maintenance"), mine.get(peer)]
        if peer == name:
            cands.append(own)
        cands += [(d.get("maintenance_for") or {}).get(peer) for q, d in docs.items()
                  if q != peer and q in bx and isinstance(d, dict) and isinstance(d.get("maintenance_for"), dict)]
        m = newest_mark(*(clean_mark(c, now) for c in cands))
        if m:
            out[peer] = m
    return out


def newest_mark(*marks):
    """Of several copies of one machine's mark (its roster, a direct message), the newest event wins (set or
    cleared)."""
    best = None
    for m in marks:
        if m and (best is None or max(m.get("at", 0), m.get("cleared", 0)) > max(best.get("at", 0),
                                                                                best.get("cleared", 0))):
            best = m
    return best


def own_mark_over(mark, booted, uptime_s, now=None):
    """On the machine itself: the work is done once it started again after the mark was set and has stayed up
    MAINT_SETTLE_S (a reinstall loses the mark anyway; the others then see it back and stable). A mark with a given
    length (fixed) never ends early: the work may take several restarts."""
    return mark_active(mark, now) and not mark.get("fixed") and booted > mark.get("at", 0) and uptime_s >= MAINT_SETTLE_S


def own_mark_active(state_dir, now=None):
    """This machine is marked for planned maintenance (its own scheduled restart and nightly update skip, like a
    reboot hold). state_dir: /var/lib/sharedbox."""
    try:
        with open(f"{state_dir}/recovery/maintenance.json") as f:
            return mark_active(clean_mark(json.load(f), now), now)
    except (OSError, ValueError):
        return False


def peer_mark_over(mark, seen, online, now):
    """On the other machines: the peer went offline after its mark was set and has been back online MAINT_SETTLE_S.
    seen: this watcher's notes about the peer ({"maint_off": mark at, "online_since": ts}). -> True when over.
    A mark with a given length (fixed) never ends early."""
    if not mark_active(mark, now) or not online or mark.get("fixed"):
        return False
    return seen.get("maint_off") == mark.get("at") and now - int(seen.get("online_since") or now) >= MAINT_SETTLE_S


# ---------------------------------------------------------------- watching the other machines

def outage_reporter(boxes, down, online):
    """Which machine reports `down` to the owner: the first in BOXES order that is online and isn't `down`
    itself, so one outage is one alert. online: set of names."""
    for name in boxes:
        if name != down and name in online:
            return name
    return None


def peer_verdict(name, p, now, alert_after_s):
    """One peer, one watch tick. p: {"online", "offline_since", "back_by", "off_on_purpose", "alerted"}.
    -> None (fine / not yet) or ("overdue", text) / ("down", text)."""
    if p.get("online") or p.get("off_on_purpose"):
        return None
    since = int(p.get("offline_since") or now)
    back_by = int(p.get("back_by") or 0)
    if back_by:
        if now >= back_by + alert_after_s:
            return "overdue", f"{name} restarted at {hm(since)} and isn't back (it expected to be by {hm(back_by)})"
        return None
    if now - since >= alert_after_s:
        return "down", f"{name} went offline at {hm(since)} without a planned restart"
    return None


def hm(ts):
    return time.strftime("%H:%M", time.localtime(int(ts)))


# ---------------------------------------------------------------- recovery SSH

def link_local_from_mac(mac):
    """The EUI-64 IPv6 link-local address a MAC gives (what the kernel and networkd make by default)."""
    b = [int(x, 16) for x in mac.split(":")]
    if len(b) != 6:
        raise ValueError(mac)
    b[0] ^= 0x02
    eui = b[:3] + [0xFF, 0xFE] + b[3:]
    groups = [f"{eui[i] << 8 | eui[i + 1]:x}" for i in range(0, 8, 2)]
    return str(ipaddress.IPv6Address("fe80::" + ":".join(groups)))


def clean_addrs(addrs):
    """Addresses safe to put in an authorized_keys from= list / firewall rule: IPv4 private or CGNAT (Tailscale),
    IPv6 link-local, ULA or Tailscale's fd7a:115c:a1e0::/48. Anything public or malformed is dropped."""
    out = []
    for a in addrs or []:
        try:
            ip = ipaddress.ip_address(str(a).split("%")[0])
        except ValueError:
            continue
        ok = ip.version == 4 and (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) \
            and not ip.is_loopback and not ip.is_unspecified
        ok = ok or ip.version == 6 and (ip.is_link_local or ip in ipaddress.ip_network("fc00::/7"))
        if ok and str(ip) not in out:
            out.append(str(ip))
    return out


KEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]{68}(?:==|=)?$")


def authorized_keys(peers, wrapper):
    """The recovery SSH server's authorized_keys: one line per peer, its key restricted to its own addresses and
    forced through the logging wrapper. peers: {name: {"key": "ssh-ed25519 AAAA...", "addrs": [...]}}."""
    lines = ["# treehouse recovery: the other machines' recovery keys (managed; edits are replaced)"]
    for name in sorted(peers):
        p = peers[name]
        key = " ".join(str(p.get("key") or "").split()[:2])
        addrs = clean_addrs(p.get("addrs"))
        if not KEY_RE.match(key) or not addrs or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
            continue
        # sshd sees a link-local client as fe80::x%<its own interface>: a plain or CIDR entry never matches
        frm = ",".join(f"{a}%*" if a.startswith("fe80:") else a for a in addrs)
        lines.append(f'from="{frm}",restrict,pty,command="{wrapper} {name}" {key} treehouse-recovery@{name}')
    return "\n".join(lines) + "\n"


def sshd_config(port, keys_file, host_key, listen=(), pam=True):
    """A self-contained sshd config for the recovery server: no Include (a broken sshd_config.d can't touch it),
    keys only, root only (the keys are forced through the wrapper), nothing forwarded."""
    lines = ["# treehouse recovery SSH server (managed; see docs/recovery.md)",
             f"Port {int(port)}"]
    lines += [f"ListenAddress {a}" for a in listen]  # nothing global: never reachable from the internet
    lines += [f"HostKey {host_key}",
              f"AuthorizedKeysFile {keys_file}",
              "AuthorizedKeysCommand none",
              "PermitRootLogin prohibit-password",
              "AllowUsers root",
              "PubkeyAuthentication yes",
              "PasswordAuthentication no",
              "KbdInteractiveAuthentication no",
              "HostbasedAuthentication no",
              "PermitEmptyPasswords no",
              # with PAM off, OpenSSH refuses an account whose password is locked ("!"), root's usual state
              f"UsePAM {'yes' if pam else 'no'}",
              "AuthenticationMethods publickey",
              "PubkeyAcceptedAlgorithms ssh-ed25519",
              "AllowAgentForwarding no",
              "AllowTcpForwarding no",
              "AllowStreamLocalForwarding no",
              "GatewayPorts no",
              "PermitTunnel no",
              "X11Forwarding no",
              "PermitUserEnvironment no",
              "PermitUserRC no",
              "StrictModes yes",
              "MaxAuthTries 2",
              "MaxSessions 4",
              "MaxStartups 4:50:10",
              "LoginGraceTime 20",
              "ClientAliveInterval 15",
              "ClientAliveCountMax 4",
              "PrintMotd no",
              "LogLevel VERBOSE",
              "PidFile none",
              "Subsystem sftp internal-sftp"]
    return "\n".join(lines) + "\n"


def defang(text):
    """Text from another machine, for email/inbox/T3: links become plain text (nothing to click) and control
    characters go."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", str(text or ""))
    text = re.sub(r"(?i)\b(https?|ftp|file|javascript|data|tg|ssh)://", r"\1[:]//", text)
    # bare domains too: mail and chat apps make example.net clickable
    return re.sub(r"(?i)(?<=[a-z0-9-])\.(?=[a-z0-9-]*[a-z][a-z0-9-]*\b)", "[.]", text)


def parse_json(text, default=None):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def clean_info(d):
    """What a machine publishes about its recovery SSH in its signed roster, checked: {key, host_key, port, addrs,
    macs}. None when there's nothing usable."""
    if not isinstance(d, dict):
        return None
    key = " ".join(str(d.get("key") or "").split()[:2])
    hk = " ".join(str(d.get("host_key") or "").split()[:2])
    if not KEY_RE.match(key) or not KEY_RE.match(hk):
        return None
    try:
        port = int(d.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    macs = [m for m in (str(x).lower() for x in (d.get("macs") or [])[:8])
            if re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", m) and m != "00:00:00:00:00:00"]
    return {"key": key, "host_key": hk, "port": port if 1 <= port <= 65535 else 0,
            "addrs": clean_addrs((d.get("addrs") or [])[:16]), "macs": macs, "ssh": bool(d.get("ssh"))}


def known_hosts(peers):
    """Recovery known_hosts: each machine's recovery host key under the alias treehouse-<name>, so the address used
    (LAN, link-local, Tailscale) never matters and a man in the middle is refused."""
    lines = []
    for name in sorted(peers):
        info = clean_info(peers[name])
        if info and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
            lines.append(f"treehouse-{name} {info['host_key']}")
    return "\n".join(lines) + ("\n" if lines else "")


def candidate_addrs(ts_ip, info, learned_ip="", neigh=None):
    """Every address to try for a machine, best first: Tailscale, its published LAN and link-local addresses, the
    LAN address net-guard learned, link-local addresses made from its MACs, and what the neighbour table has for
    those MACs. neigh: {mac: [ip, ...]}."""
    out = []
    for a in [ts_ip, *(info or {}).get("addrs", []), learned_ip]:
        if a and a not in out and clean_addrs([a]):
            out.append(a)
    for mac in (info or {}).get("macs", []):
        for a in (neigh or {}).get(mac, []):
            if a not in out and clean_addrs([a]):
                out.append(a)
        try:
            ll = link_local_from_mac(mac)
        except ValueError:
            continue
        if ll not in out:
            out.append(ll)
    return out
