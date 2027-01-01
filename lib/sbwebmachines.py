"""The Machines tab (lib/sharedbox-web), and what the machines in BOXES tell each other: this machine's summary
(/api/box), the poller that asks the others, turning machines on and off, and the main role's hand-over package."""

import hmac
import html
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import sbbackupauto
import sbcommon as sb
import sbcheckq
import sbdistro
import sbfed
import sbnixremote
import sbpower
import sbrunning
import sbuptime
import sbwebcore as core
import sbwebstats
from sbwebcore import BOX_LIST, CFG, PUBLIC, USER_RE, box_ip, here_name, peers_lock, plain_ip
from sbwebhtml import NO_SLOT, ago_text, display_names, meter_color, plural, safe_url, size
from sbwebstats import last_active, private_users, real_disk, sample_step

LEVEL = {"calm": ("ok", "Normal"), "moderate": ("warn", "Busy"), "busy": ("bad", "Overloaded")}  # one word per state

# Each box answers GET /api/box on its tailnet port with a few box-level numbers, only to the boxes in BOXES.
# A background thread asks the others every PEER_EVERY seconds (short timeout), so a dead box never slows a page.
PEER_EVERY = 30
PEER_TIMEOUT = 3
PEER_MAX_BYTES = 16384
PEERS = {}       # box name -> {"ip", "data", "seen", "err", "busy"}
PEER_IPS = set()  # who may read /api/box
_box_cache = []  # [time, summary]
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # straight to the tailnet, never a proxy
SUMMARY_PCT = ("mem", "disk_free")


def box_summary():
    """This machine's numbers for the others: no per-user data. Cached 15 s; no subprocess."""
    now = time.time()
    if _box_cache and now - _box_cache[0] < 15:
        return _box_cache[1]
    b = sb.box_load()
    rows = sbwebstats.metrics_tail(900)  # the health job runs as root, so its disk numbers are right (this service can't see /home)
    last = rows[-1] if rows else {}
    mem = last.get("mem")
    if mem is None and b["mem_total"]:
        mem = round(100 * (1 - b["mem_avail"] / b["mem_total"]), 1)
    ip = box_ip()
    t3 = (CFG.get("OWNER_T3_PORT") or "").strip()
    name = next((n for n, i in BOX_LIST if i == ip), core.HOST)
    upd = sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {}
    disk = real_disk()
    d = {"v": 1, "name": name, "version": sbdistro.running_version(upd)[:12], "ncpu": b["ncpu"],
         "load1": round(b["loadavg"][0], 2), "level": b["level"], "mem": mem, "disk_free": last.get("disk_free"),
         # added later (older boxes leave them out; clean_summary keeps them optional): CPU busy %, memory and disk
         # in bytes, and who is active now (people who hid their activity with `box where --private` never are)
         "cpu": last.get("cpu"), "mem_used_b": max(0, b["mem_total"] - b["mem_avail"]), "mem_total_b": b["mem_total"],
         "disk_free_b": disk[1] if disk else None, "disk_total_b": disk[0] if disk else None,
         "people": active_people(rows),
         "dashboard": PUBLIC + "/_box/me" if PUBLIC else f"http://{ip}:{CFG['WEB_PORT']}/",
         "t3": "" if not t3.isdigit() else PUBLIC + "/_box/app" if PUBLIC else f"http://{ip}:{t3}"}
    # agent balancing on the other machines (lib/sbbalance.py): memory pressure, free memory and how many agents run
    d.update((k, round(b[k], 1)) for k in sb.PRESSURE)   # the other two: what an overloaded machine is short of
    d["psi_io_full"] = b.get("psi_io_full", 0.0)
    if sbnixremote.defer_remote_build(b["psi_io"]):
        d["nix_defer"] = True
    d["load5"] = round(b["loadavg"][1], 2)
    d["mem_avail_b"] = b["mem_avail"]
    import sbmulti
    d.update(sbmulti.session_numbers(sb, CFG))   # agent sessions, and whether a person is using this machine now
    d["maintenance"] = sbmulti.in_maintenance(sb, name, here=True)
    # every account's T3 Code version and state (the janitor tick's t3.json): the owner Machines card shows drift
    t3s = sb.read_json(sb.T3_STATE, {}) or {}
    d["checks"] = sbcheckq.checks_summary(sbcheckq.read_state())
    d["t3_target"] = str(t3s.get("target") or sb.t3_box_version())
    d["t3_accounts"] = {n: {"v": str(r.get("version") or ""), "s": str(r.get("state") or "")}
                        for n, r in (t3s.get("accounts") or {}).items() if isinstance(r, dict)}
    d["backup"] = sbbackupauto.line(sb.load_config(), sb.read_json(os.path.join(sb.STATE_DIR, "backup.json"), {}) or {}, now)
    _box_cache[:] = [now, d]
    return d


def active_people(rows, window=600):
    """Accounts that used the CPU in the last `window` seconds (from the health sampler), minus anyone who hid their
    activity (`box where --private`). Sorted, at most 30."""
    if not rows:
        return []
    step = sample_step(rows)
    now = time.time()
    hidden = private_users()
    names = set((rows[-1].get("users") or {}).keys())
    out = []
    for n in sorted(names - hidden):
        seen = last_active(rows, n, step)
        if seen and now - seen < window and USER_RE.fullmatch(n):
            out.append(n)
    return out[:30]


def clean_summary(d):
    """A peer's /api/box answer, keeping only known fields with sane values; None if it isn't one."""
    if not isinstance(d, dict) or d.get("v") != 1:
        return None

    def num(v, lo, hi):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None
    out = {k: num(d.get(k), 0, 100) for k in SUMMARY_PCT}
    out["load1"] = num(d.get("load1"), 0, 1e5)
    out["cpu"] = num(d.get("cpu"), 0, 100)
    for k in ("mem_used_b", "mem_total_b", "disk_free_b", "disk_total_b"):
        out[k] = num(d.get(k), 0, 1 << 60)
    ppl = d.get("people")
    out["people"] = [p for p in ppl if isinstance(p, str) and USER_RE.fullmatch(p)][:30] \
        if isinstance(ppl, list) else None
    # what the balancer judges a machine by (sbmulti.score), so "most room" here is what it would say
    out.update((k, num(d.get(k), 0, 100)) for k in sb.PRESSURE)
    out["psi_io_full"] = num(d.get("psi_io_full"), 0, 100)
    out["load5"] = num(d.get("load5"), 0, 1e5)
    out["mem_avail_b"], out["agents"] = num(d.get("mem_avail_b"), 0, 1 << 60), num(d.get("agents"), 0, 1e5)
    import sbmulti
    if "link" in d:
        out["link"] = sbmulti.clean_link(d["link"])
    out["wifi"] = d.get("wifi") is True
    out["person"], out["maintenance"] = d.get("person") is True, d.get("maintenance") is True
    ncpu = num(d.get("ncpu"), 1, 4096)
    out["ncpu"] = int(ncpu) if ncpu else None
    out["level"] = d.get("level") if d.get("level") in ("calm", "moderate", "busy") else ""
    v = d.get("version")
    out["version"] = v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._-]{0,40}", v) else ""
    for k in ("dashboard", "t3"):
        u = d.get(k)
        out[k] = safe_url(u) if isinstance(u, str) and len(u) <= 300 else ""
    b = d.get("backup")
    out["backup"] = b if isinstance(b, str) and re.fullmatch(r"Backups: [A-Za-z0-9 ,-]{1,150}", b) else ""
    c = d.get("checks")
    out["checks"] = ({k: int(c[k]) for k in ("slots", "holding", "waiting")}
                     if isinstance(c, dict) and all(isinstance(c.get(k), int) and not isinstance(c.get(k), bool)
                                                    and 0 <= c[k] <= 10000 for k in ("slots", "holding", "waiting"))
                     else None)
    tv = d.get("t3_target")
    out["t3_target"] = tv if isinstance(tv, str) and sb.T3_VERSION_RE.fullmatch(tv) else ""
    acc = d.get("t3_accounts")
    out["t3_accounts"] = {n: {"v": r.get("v") if sb.T3_VERSION_RE.fullmatch(str(r.get("v") or "")) else "",
                              "s": r.get("s") if r.get("s") in ("running", "asleep", "off", "legacy") else ""}
                          for n, r in list(acc.items())[:60]
                          if isinstance(n, str) and USER_RE.fullmatch(n) and isinstance(r, dict)} \
        if isinstance(acc, dict) else {}
    return out


def peer_url(ip):
    return f"http://{ip}:{CFG['WEB_PORT']}/api/box"


def fetch_peer(name, ip):
    data, err = None, ""
    try:
        start = time.monotonic()
        with _OPENER.open(peer_url(ip), timeout=PEER_TIMEOUT) as r:
            body = r.read(PEER_MAX_BYTES + 1)
        data = clean_summary(json.loads(body)) if len(body) <= PEER_MAX_BYTES else None
        if data:
            data["reply_ms"] = round(1000 * (time.monotonic() - start))
        err = "" if data else "gave an answer this machine doesn't understand"
    except urllib.error.HTTPError as ex:
        ex.close()
        err = {404: "needs a treehouse update", 403: "doesn't list this machine in BOXES yet"}.get(ex.code, f"error {ex.code}")
    except Exception:  # noqa: BLE001 - refused, timed out, bad JSON: all just "not reachable"
        err = "not reachable"
    with peers_lock:
        p = PEERS.get(name)
        if not p or p["ip"] != ip:
            return
        p.update(busy=False, err=err)
        if data:
            p.update(data=data, seen=time.time())


def peers_tick():
    """Re-read BOXES (no restart needed after `box friends boxes`) and ask every other machine once."""
    cur = sb.boxes(sb.load_config())
    todo = []
    with peers_lock:
        BOX_LIST[:] = list(cur.items())
        PEER_IPS.clear()
        PEER_IPS.update(cur.values())
        for n in list(PEERS):
            if PEERS[n]["ip"] != cur.get(n):
                del PEERS[n]
        for n, ip in cur.items():
            if ip == core.SELF_IP:
                continue
            p = PEERS.setdefault(n, {"ip": ip, "data": None, "seen": 0, "err": "", "busy": False})
            if not p["busy"]:
                p["busy"] = True
                todo.append((n, ip))
    for n, ip in todo:
        threading.Thread(target=fetch_peer, args=(n, ip), daemon=True).start()


def peers_loop():
    while True:
        try:
            peers_tick()
        except Exception as ex:  # noqa: BLE001
            print(f"peers: {ex!r}", file=sys.stderr, flush=True)
        time.sleep(PEER_EVERY)


HANDOVER_FILE = os.path.join(sb.STATE_DIR, "fed", "handover.json")


def handover_body(ip, hid):
    """The hand-over package root wrote while it hands the main role to another machine (lib/sbfed.py), if `ip` is
    that machine's address in BOXES and `hid` is the hand-over's id (only root on both machines knows it: any
    account on that machine shares its address); else None. Signed by root, so this process only passes it on."""
    ip = plain_ip(ip)
    if not isinstance(hid, str) or not re.fullmatch(r"[0-9a-f]{32}", hid):
        return None
    try:
        with open(HANDOVER_FILE) as f:
            body = f.read((16 << 20) + 1)
        doc = json.loads(json.loads(body).get("doc") or "{}")
        to, want = doc.get("to"), str(doc.get("id") or "")
    except (OSError, ValueError, AttributeError):
        return None
    if not hmac.compare_digest(want.encode(), hid.encode()):
        return None
    return body if to and sb.boxes(CFG).get(to) == ip else None


_conf_seen = [0]


def peer_allowed(ip):
    """May this address read what the machines tell each other? BOXES is read again when its file changed: a machine that was just
    added asks within the same second, and one that was just removed is out at once."""
    ip = plain_ip(ip)
    if ip in ("127.0.0.1", "::1") or ip == core.SELF_IP:
        return True
    try:
        changed = os.stat(sb.CONF_PATH).st_mtime_ns
    except OSError:
        changed = 0
    if changed != _conf_seen[0]:
        now = set(sb.boxes(sb.load_config()).values())
        with peers_lock:
            _conf_seen[0] = changed
            PEER_IPS.clear()
            PEER_IPS.update(now)
    with peers_lock:
        return ip in PEER_IPS


# ---------- adding and removing machines (lib/sbadminjoin.py; root writes the view, the owner Machines tab shows it) ----------

JOINS_VIEW = os.path.join(sb.STATE_DIR, "fed", "joins-view.json")
JOINS_SHOW_S = 86400      # a machine that joined completely, or a code that ended, stays on the tab this long


def joins_view():
    v = sb.read_json(JOINS_VIEW, {}) or {}
    return v if isinstance(v, dict) else {}


def is_main():
    """Only the main machine adds and removes others."""
    try:
        return sbfed.role(sb.load_config(), sb.STATE_DIR, here_name()) == "primary"
    except (OSError, ValueError):
        return False


def joins_waiting():
    """Could a new machine join right now? If not, /api/peer/join isn't there."""
    return joins_view().get("open") is True


JOIN_DOT = {"joined": "ok", "incomplete": "warn", "expired": "mut", "cancelled": "mut", "removed": "mut"}


def join_rows(btn, now):
    """New machines on their way, and what is left of removed ones."""
    e, out, v = html.escape, [], joins_view()
    for j in v.get("joining") or []:
        name, state = str(j.get("name") or ""), str(j.get("state") or "")
        if state in ("joined", "expired", "cancelled", "removed") and now - float(j.get("ended") or 0) > JOINS_SHOW_S:
            continue
        mark = "<span class='spin'></span>" if j.get("waiting") else f"<span class='dot {JOIN_DOT.get(state, 'warn')}'></span>"
        until = f" The code works until {time.strftime('%a %H:%M %Z', time.localtime(j['expires']))}." if j.get("expires") else ""
        steps = "".join(f"<li>{e(str(s.get('text') or ''))}</li>" for s in j.get("steps") or [])
        lack = "".join(f"<li>{e(str(m.get('text') or ''))}" + (f" {e(str(m['fix']))}" if m.get("fix") else "") + "</li>"
                       for m in j.get("missing") or [])
        warn = "".join(f"<p><span class='dot warn'></span>{e(str(w))}</p>" for w in j.get("warnings") or [])
        off = btn("machines", "Cancel the code", name, extra="<input type='hidden' name='op' value='cancel'>", small=True,
                  primary=False) if state in ("open", "installing") else ""
        out.append(f"<div class='jn'><p>{mark}{e(str(j.get('message') or '')).replace(e(name), f'<b>{e(name)}</b>', 1)}{until}</p>{warn}"
                   + (f"<p class='sub'>Still missing:</p><ul class='sub'>{lack}</ul>" if lack else "")
                   + (f"<details><summary>What happened so far</summary><ul class='sub'>{steps}</ul></details>" if steps else "") + off + "</div>")
    for r in v.get("removed") or []:
        if now - float(r.get("at") or 0) > 7 * JOINS_SHOW_S:
            continue
        on = [str(x) for x in r.get("still_listed_on") or []]
        left = "".join(f"<li>{e(str(x))}</li>" for x in r.get("left") or [])
        wait = f" {e(', '.join(on))} still {'lists' if len(on) == 1 else 'list'} it, until back on and up to date." if on else ""
        out.append(f"<div class='jn'><p><span class='dot {'warn' if on else 'mut'}'></span><b>{e(str(r.get('name')))}</b> was removed.{wait}</p>"
                   + (f"<details><summary>What removing it can't take back</summary><ul class='sub'>{left}</ul></details>" if left else "") + "</div>")
    return "".join(out)


def add_machine_card(btn):
    """Owner, on the main machine: "Add a machine", and how far the new ones are."""
    if not is_main():
        return ("<div class='card' style='margin-top:12px'><h3>Add a machine</h3><p class='sub'>Machines are added on the main machine's "
                "dashboard.</p></div>")
    form = btn("machines", "Make a code", "", extra=(
        "<input type='hidden' name='op' value='add'>"
        "<label>Name for the new machine <input name='name' required maxlength='31' pattern='[A-Za-z][A-Za-z0-9\\-]*' "
        "autocapitalize='none' autocomplete='off' spellcheck='false'></label>"
        "<label class='ck'><input type='checkbox' name='owner_ssh' value='1'> Let my own account sign in from it on my other machines. "
        "Your agents there can then use the others too; leave it off for a machine other people can get at.</label>"), attrs=" class='jf'")
    return (f"<div class='card' style='margin-top:12px'><h3>Add a machine</h3>{join_rows(btn, time.time())}"
            "<p class='sub'>You get a code. Start the new computer from the treehouse stick and type it in when it asks, or give it to your "
            f"agent. The new machine then links with all the others by itself.</p>{form}</div>")


def machine_added_card(res):
    """The code, shown this once."""
    e, name = html.escape, str(res.get("name") or "")
    until = time.strftime("%a %H:%M %Z", time.localtime(float(res.get("expires") or 0)))
    return (f"<div class='cfb' style='margin-bottom:16px'><p><b>The code for {e(name)}</b></p><p><code class='jc'>{e(str(res.get('code') or ''))}</code></p>"
            f"<p>Type it on the new computer when the treehouse stick asks for it. It works once, for the name {e(name)}, until {e(until)}, and "
            "isn't shown again. Whoever has it can add a computer to your machines, so don't send it to anyone.</p></div>")


def machine_remove_card(res, btn):
    """Remove, second step: what it means, then the button."""
    e, box = html.escape, str(res.get("box") or "")
    lines = "".join(f"<p><span class='dot warn'></span>{e(str(w))}</p>" for w in res.get("warnings") or [])
    return (f"<div class='cfb' style='margin-bottom:16px'><p><b>Remove {e(box)}?</b></p>{lines}<div class='cfa'>"
            + btn("machines", f"Remove {box}", box, extra="<input type='hidden' name='op' value='remove'>", small=True, danger=True)
            + "<a href='?tab=machines#machines' class='cfx'>Cancel</a></div></div>")


def next_restart():
    """"next reboot Wed 04:00" for the machine line, or "" when no reboot is planned."""
    rb = sb.reboot_info(sb.load_config())
    if not rb["at"]:
        return ""
    if rb["postponed"]:
        return f"restart waiting for agents to finish (by {time.strftime('%H:%M %Z', time.localtime(rb['latest']))})"
    return "next automatic restart " + time.strftime("%a %H:%M %Z", time.localtime(rb["at"]))


def machine_rows(allowed=None):
    """[(name, ip, here, summary or {}, state)] for the Machines tab: this machine first-hand, the others from the
    poller. allowed: names this viewer has an account on (None = all of BOXES). state: online | checking | offline,
    with why/seen for offline."""
    with peers_lock:
        lst = list(BOX_LIST)
        peers = {n: dict(p) for n, p in PEERS.items()}
    here_d = box_summary()
    if not any(ip == core.SELF_IP for _, ip in lst):  # no BOXES (or this machine isn't in it): just this one
        lst = [(here_d.get("name") or core.HOST, core.SELF_IP or "")] + [x for x in lst if x[1] != core.SELF_IP]
    now = time.time()
    out = []
    for name, ip in lst:
        here = ip == core.SELF_IP or (not ip and name == (here_d.get("name") or core.HOST))
        if allowed is not None and not here and name not in allowed:
            continue
        p = peers.get(name) or {}
        d = here_d if here else p.get("data")
        fresh = here or bool(d and now - p.get("seen", 0) < 3 * PEER_EVERY)
        if fresh:
            st = {"state": "online"}
        elif p.get("busy") and not p.get("err") and not d:
            st = {"state": "checking"}
        else:
            st = {"state": "offline", "why": p.get("err") or "not reachable", "seen": p.get("seen") or 0}
        out.append((name, ip, here, (d or {}) if fresh else {}, st))
    out.sort(key=lambda r: not r[2])
    return out


WAITS = {"psi_cpu": "the processor", "psi_mem": "memory", "psi_io": "disk reads and writes"}
DISK_LOW = 10   # % free


def waits_for(d):
    """What programs on a busy or overloaded machine wait for: "the processor and memory". An older treehouse doesn't send
    all three, so then only what is known to be short, or all three when nothing is."""
    lim = 1 if d.get("level") == "busy" else 0
    known = {k: d[k] / sb.PRESSURE[k][lim] for k in WAITS if isinstance(d.get(k), (int, float))}
    short = [k for k in known if known[k] > 1]
    if not short and len(known) == len(WAITS):
        short = [max(known, key=known.get)]   # rounded down to the limit
    if len(short) == 1:
        return WAITS[short[0]]
    words = [WAITS[k] for k in short or WAITS]
    return ", ".join(words[:-1]) + (" and " if short else " or ") + words[-1]


def disk_low(d):
    return isinstance(d.get("disk_free"), (int, float)) and d["disk_free"] < DISK_LOW


def machine_trouble(name, d, st, power):
    """What's wrong with one machine right now, as the end of a sentence about it, or "". Turned off on purpose isn't."""
    if st["state"] == "offline" and st["why"] == "not reachable" and not power_hold(power, name):
        return "doesn't answer. It may be turned off or off the network."
    if st["state"] != "online":
        return ""
    disk = f"has only {d['disk_free']:.0f}% of its disk free." if disk_low(d) else ""
    if d.get("level") == "busy":
        return f"is overloaded: programs there wait for {waits_for(d)}." + (f" It also {disk}" if disk else "")
    return disk


def most_room(rows):
    """Which of these machines the balancer sees as having the most room for new agent work ("" with balancing off, or
    fewer than two machines to compare, or when that one is overloaded: its card says so, and the two would clash)."""
    import sbbalance
    import sbmulti
    on = [(name, d) for name, _, _, d, st in rows if st["state"] == "online" and d]
    if len(on) < 2 or not sbbalance.enabled(CFG):
        return ""
    speeds = sbmulti.speeds(CFG)
    now = time.time()
    here = next((name for name, _, local, _, _ in rows if local), "")
    source = dict(on).get(here, {})
    rooms = {n: sbmulti.score(d, speeds.get(n, 1.0), local=n == here, now=now)
             if n == here or not sbmulti.transfer_reason(source, d, bulk=False, now=now) else 0 for n, d in on}
    name = min(rooms, key=lambda n: (-rooms[n], n != here, n))
    room = rooms[name]
    if dict(on)[name].get("level") == "busy":
        return ""
    return (f"<b>{html.escape(name)}</b> has the most room for new agent work right now." if room > 0 else
            "No machine has room for more agent work right now; what's running keeps running.")


def machine_problems():
    """[(machine, what's wrong)] now, for the owner "Needs you"."""
    power = sbpower.read_power(os.path.join(sb.STATE_DIR, sbpower.POWER_REL))
    bad = [(name, machine_trouble(name, d, st, power)) for name, _, _, d, st in machine_rows()]
    return [x for x in bad if x[1]]


def machines_tab(owner, allowed, where, links=None, btn=None, slot=None):
    try:
        return machines_section(owner, allowed, display_names(where), links, btn=btn, slot=slot)
    except Exception as ex:  # noqa: BLE001 - a bad peer answer must never take the page down
        print(f"machines: {ex!r}", file=sys.stderr, flush=True)
        return "<p class='err'>Couldn't load the machines. Reload the page in a minute.</p>"


def t3_versions_line(d, names):
    """The owner Machines card: the accounts whose T3 isn't on the machine's version yet; "" when all are."""
    e = html.escape
    target, acc = d.get("t3_target") or "", d.get("t3_accounts") or {}
    behind = sorted((n, r) for n, r in acc.items() if r.get("v") and r.get("v") != target)
    if not target or not behind:
        return ""
    return (f"<div class='mf sub'>T3 is <code>{e(target)}</code>, but "
            + ", ".join(f"{e(names.get(n) or n)} still has <code>{e(r['v'])}</code>"
                        + (" (T3's own service)" if r.get("s") == "legacy" else "") for n, r in behind[:8])
            + (f" and {len(behind) - 8} more" if len(behind) > 8 else "")
            + ". It moves over by itself once nothing has run in it for a while.</div>")


OFFLINE_WHY = {"not reachable": "It doesn't answer. It may be turned off, asleep or off the network.",
               "needs a treehouse update": "It runs an older treehouse that can't share its numbers yet.",
               "doesn't list this machine in BOXES yet": "It doesn't list this machine as one of yours yet.",
               "gave an answer this machine doesn't understand": "It answered in a way this machine doesn't understand."}


def link_lines(name, here, owner, links):
    """A machine card's T3 link trouble (lib/sblinkfix.py). A friend: their own link with that machine (links:
    `box _portal status`'s t3_links). The owner: every account's, as this machine's tick published them."""
    import sblinkfix
    if not owner:
        v = (links or {}).get(name)
        return [sblinkfix.line(name, v, ago_text)] if isinstance(v, dict) and not here else []
    out = []
    for v in (sb.read_json(sblinkfix.STATUS, {}) or {}).values():
        ms = v.get("machines") if isinstance(v, dict) else None
        if here or not isinstance(ms, list) or name not in ms:
            continue
        n = int(v.get("accounts") or 0)
        head = (f"T3 links from {here_name()} to {name} keep failing for {n} account{'s' if n != 1 else ''}.")
        tail = (f" An agent looked at it: {v['result']}" if v.get("result") else
                " An agent is looking at it." if v.get("sent") else " It's been reported; an agent will look at it.")
        out.append(head + tail)
    return out[:4]


def power_hold(power, name):
    """Who turned this machine off on purpose ("?" if not known), or "" (lib/sbpower.py)."""
    if not sbpower.hold_active(power.get("holds") or {}, power.get("machines") or {}, name):
        return ""
    return str(((power.get("holds") or {}).get(name) or {}).get("by") or "?")


def power_controls(btn, name, here, state, power):
    """A machine card's Turn on / Turn off (owner only; treehouse never turns a machine off by itself).
    Turn off first asks what runs there (power-ask), and the confirmation card says it before anything happens."""
    e = html.escape
    rep = (power.get("machines") or {}).get(name)
    if state == "online":
        return ("<div class='mf'>" + btn("power", "Turn off", name, extra="<input type='hidden' name='op' value='ask'>",
                                         small=True, primary=False) + "</div>")
    if state != "offline":
        return ""
    macs, why = sbpower.wake_target(rep) if rep else ([], "")
    if rep is None:
        return ("<div class='mf sub'>It can be turned on from here once it has run this treehouse version for a few "
                "minutes; until then, use its power button.</div>")
    if not macs:
        return f"<div class='mf sub'>It can't be turned on over the network: {e(why)}. Use its power button.</div>"
    note = f"<div class='sub' style='margin-top:6px'>It may not work: {e(why)}.</div>" if why else ""
    return ("<div class='mf'>" + btn("power", "Turn on", name, extra="<input type='hidden' name='op' value='wake'>",
                                     small=True) + note + "</div>")


def power_confirm_card(res, btn):
    """Turn off, second step: what runs on that machine for every account, the warnings, then the button."""
    e = html.escape
    box = str(res.get("box") or "")
    accts = res.get("accounts") or []
    rows = []
    for a in accts[:20]:
        items = ", ".join(f"{e(sbrunning.KIND_LABEL.get(i.get('kind'), str(i.get('kind') or '')).lower())} "
                          f"{e(sb.printable(str(i.get('name') or ''))[:60])}" for i in a.get("items") or [])
        more = f" and {a['more']} more" if a.get("more") else ""
        rows.append(f"<li><b>{e(str(a.get('user') or '?'))}</b>: {items}{more}</li>")
    running = (f"<p>Running on {e(box)} now:</p><ul style='margin:0 0 10px'>{''.join(rows)}</ul>" if rows else
               f"<p>Nothing of anyone's is running on {e(box)} now.</p>")
    lines = [f"{b[:1].upper() + b[1:]} is running there: wait for it to finish if you can."
             for b in res.get("busy") or []] + [str(w) for w in res.get("warnings") or []]
    warn = "".join(f"<p><span class='dot warn'></span>{e(w)}</p>" for w in lines)
    return (f"<div class='cfb' style='margin-bottom:16px'><p><b>Turn off {e(box)}?</b></p>{running}{warn}"
            "<p class='sub'>Everything there stops cleanly and files are kept. Servers and databases start again "
            "when it's turned on; agent sessions don't.</p><div class='cfa'>"
            + btn("power", f"Turn off {box}", box, extra="<input type='hidden' name='op' value='off'>", small=True,
                  danger=True)
            + "<a href='?tab=machines#machines' class='cfx'>Cancel</a></div></div>")


def power_unconfirmed_card(res, btn):
    """Turn off refused: no machine that's on could be told to leave it off (they'd wake it again). Say so, and
    offer to turn it off anyway."""
    e = html.escape
    box = str(res.get("box") or "")
    return (f"<div class='cfb' style='margin-bottom:16px'><p><span class='dot warn'></span>"
            f"{e(sb.printable(str(res.get('error') or ''))[:400])}</p><div class='cfa'>"
            + btn("power", f"Turn off {box} anyway", box,
                  extra="<input type='hidden' name='op' value='off'><input type='hidden' name='force' value='1'>",
                  small=True, danger=True)
            + "<a href='?tab=machines#machines' class='cfx'>Cancel</a></div></div>")


def history_summary(now):
    """Use the main machine's signed peer reports, never its local scheduling flag as a fleet summary."""
    if not is_main():
        if str(CFG.get("SUCCESSOR_COPIES") or "").lower() == "on" and CFG.get("SUCCESSOR_STANDBY") == here_name():
            return "This machine is configured to save T3 history. Check the main machine for transfer results."
        return "Check the main machine for recent T3 history copies."
    lines = []
    hours = sb.backup_every(CFG)
    reports = joins_view().get("histories") or {}
    for name, _ in BOX_LIST:
        rec = reports.get(name) if isinstance(reports, dict) else None
        if not isinstance(rec, dict) or rec.get("source") != here_name():
            continue
        ts, saved = rec.get("ts"), rec.get("saved")
        if (type(ts) is not int or type(saved) is not int or not -300 <= now - ts <= 1800
                or not 0 <= now - saved <= hours * 7200 or saved > ts):
            continue
        drill = rec.get("drill")
        detail = "no recent restore test"
        if isinstance(drill, dict) and type(drill.get("capture")) is int and 0 < drill["capture"] <= saved:
            age = now - drill["capture"]
            if age <= 86400 + hours * 3600:
                detail = ("restore test passed" if drill.get("ok") is True else "restore test failed")
                detail += " for the copy from " + ago_text(drill["capture"])
        lines.append(f"{name} saved T3 history {ago_text(saved)} ({detail}).")
    return " ".join(lines) or "No standby has reported a recent T3 history copy."


def machines_section(owner=False, allowed=None, names=None, links=None, btn=None, slot=None):
    """The Machines tab: one card per machine this viewer has an account on, ones with a problem first, with live CPU,
    memory (in use, not cache), disk, who is active and how many agent sessions run. The owner also sees the treehouse
    version and links to each machine, and Turn on / Turn off (power_controls). T3 links with a machine that keep
    failing show on its card."""
    e = html.escape
    names = names or {}
    rows = machine_rows(allowed)
    power = sbpower.read_power(os.path.join(sb.STATE_DIR, sbpower.POWER_REL))
    rows.sort(key=lambda r: not machine_trouble(r[0], r[3], r[4], power))  # stable: this machine stays first otherwise
    cards, main_here = [], bool(owner and btn) and is_main()
    now = time.time()
    samples = sbwebstats.metrics_tail(86400) if owner else []
    availability = sbuptime.summary(samples, now - 86400, now)
    for name, ip, here, d, st in rows:
        off_note = ""
        if st["state"] == "online":
            cls, word = LEVEL.get(d.get("level"), ("ok", ""))
            trouble = machine_trouble(name, d, st, power)
            if trouble:
                if d.get("level") != "busy":
                    cls, word = "warn", "Disk nearly full"
                see = (" <a href='?tab=running'>See what's running</a>" if owner and here and d.get("level") == "busy"
                       else "")
                off_note = f"<p class='mwhy'>It {e(trouble)}{see}</p>"
            elif d.get("level") == "moderate":
                off_note = f"<p class='sub' style='margin:8px 0 0'>Programs there sometimes wait for {waits_for(d)}.</p>"
            state = f'<span class="dot {cls}"></span>Online' + (f" · {word}" if word else "") + (
                "<span class='mut' style='margin-left:6px'>(this machine)</span>" if here else "")
        elif st["state"] == "checking":
            state = '<span class="spin"></span><span class="mut">Checking</span>'
        else:
            seen = f"Last seen {ago_text(st['seen'])}. " if st.get("seen") else ""
            why = OFFLINE_WHY.get(st["why"], st["why"][:1].upper() + st["why"][1:] + ".")
            hold = power_hold(power, name)
            if hold and st["why"] == "not reachable":
                why = f"Turned off on purpose{' by ' + hold if hold != '?' else ''}; it stays off until it's turned on."
            state = '<span class="dot bad"></span>Offline'
            off_note = (f"<p class='sub' style='margin:8px 0 0'>{e(seen)}{e(why)} Nothing on {e(here_name())} is "
                        "affected: your files, servers and agents here keep working.</p>")

        def meter(label, pct, text, sub=""):
            if pct is None:
                return f'<div class="m"><h4>{e(label)}</h4><div class="mv mut">–</div></div>'
            pct = max(0.0, min(100.0, float(pct)))
            color = meter_color(pct)
            return (f'<div class="m"><h4>{e(label)}</h4><div class="mv">{text}</div>'
                    f'<div class="bar"><i style="width:{pct:.0f}%;background:{color}"></i></div>'
                    + (f'<div class="sub">{sub}</div>' if sub else "") + "</div>")
        ncpu = d.get("ncpu")
        if ncpu and d.get("cpu") is not None:   # like memory: how much of what there is
            used = f"{d['cpu'] / 100 * ncpu:.1f}".removesuffix(".0")
            cpu = meter("CPU", d["cpu"], f"{used} <small>of {ncpu} cores</small>", f"in use, {d['cpu']:.0f}%")
        else:
            cpu = meter("CPU", d.get("cpu"), f"{d['cpu']:.0f}% busy" if d.get("cpu") is not None else "")
        if d.get("mem_total_b"):
            used, tot = d.get("mem_used_b") or 0, d["mem_total_b"]
            mem = meter("Memory", 100 * used / tot, f"{e(size(used))} <small>of {e(size(tot))}</small>", "in use")
        else:
            mem = meter("Memory", d.get("mem"), f"{d.get('mem') or 0:.0f}% in use")
        if d.get("disk_total_b"):
            free, tot = d.get("disk_free_b") or 0, d["disk_total_b"]
            disk = meter("Disk", 100 * (tot - free) / tot, f"{e(size(tot - free))} <small>of {e(size(tot))}</small>",
                         f"{e(size(free))} free")
        else:
            disk = meter("Disk", None if d.get("disk_free") is None else 100 - d["disk_free"],
                         f"{d.get('disk_free') or 0:.0f}% free")
        ppl = d.get("people")
        if ppl is None:
            who = "<span class='mut'>Not known (that machine needs a treehouse update)</span>" if st["state"] == "online" else "<span class='mut'>–</span>"
        elif ppl:
            who = ", ".join(e(names.get(n) or n) for n in ppl)
        else:
            who = "<span class='mut'>Nobody right now</span>"
        if isinstance(d.get("agents"), (int, float)):
            who += f" <span class='sub'>· {plural(int(d['agents']), 'agent session')}</span>"
        extra = ""
        if owner:
            goto = " · ".join(f'<a href="{e(d[k])}">{label}</a>' for k, label in
                               (("dashboard", "Open its dashboard"), ("t3", "Open its T3")) if d.get(k) and not here)
            ver = f"treehouse version <code>{e(d['version'])}</code>" if d.get("version") else ""
            about = (goto, ver, f"address {e(ip)}" if ip else "", next_restart() if here else "")
            extra = "<div class='mf sub'>" + " · ".join(x for x in about if x) + "</div>"
            if d.get("backup"):
                extra += f"<div class='mf sub'>{e(d['backup'])}</div>"
            observed = availability.get(name) or (availability.get("local") if here else None)
            if observed and observed["answered_pct"] is not None:
                extra += (f"<div class='mf sub'>Dashboard uptime over 24 hours · {observed['answered_pct']:.3f}% "
                          f"of observed time · {observed['down_s']}s down · {observed['unknown_s']}s unobserved</div>")
            extra += t3_versions_line(d, names)
        body = (f'<div class="ms">{cpu}{mem}{disk}</div>'
                f'<div class="mw"><span class="sub">Using it now:</span> {who}</div>') if st["state"] == "online" else ""
        try:
            lk = link_lines(name, here, owner, links)
        except Exception as ex:  # noqa: BLE001 - never in the way of the card
            print(f"machines links: {ex!r}", file=sys.stderr, flush=True)
            lk = []
        lk = "".join(f"<div class='mf sub'><span class='dot warn'></span>{e(x)}</div>" for x in lk)
        pw = power_controls(btn, name, here, st["state"], power) if owner and btn else ""
        if owner and btn and not here and main_here:
            pw += "<div class='mf sub'>" + btn("machines", "Remove this machine", name, small=True, primary=False, link=True, what=name,
                                           extra="<input type='hidden' name='op' value='remove-ask'>") + "</div>"
        cards.append(f'<div class="mach card"><div class="mh"><h3>{e(name)}</h3><div class="mst">{state}</div></div>'
                     f'{off_note}{body}{extra}{lk}{pw}</div>')
    intro = " ".join(x for x in (
        "" if owner else "The machines your account is on. Your files stay on the machine they're on.", most_room(rows)) if x)
    if owner and sbuptime.public_target(CFG):
        public = sbuptime.public_summary(CFG, samples, now - 86400, now)
        lines = list(sbuptime.public_lines(public)) or ["Public site · waiting for the first check"]
        intro += "".join(f"<br>{e(line)}" for line in lines) + " · last 24 hours from this machine"
    succ = add_machine_card(btn) if owner and btn else ""
    if owner and len(BOX_LIST) >= 2:
        mode = str(CFG.get("SUCCESSOR_MODE") or "off").strip().lower()
        pill = "ok" if mode == "active" else "warn" if mode == "watch" else "mut"
        label = {"active": "On", "watch": "Watch only", "off": "Off"}.get(mode, mode)
        succ += (f"<div class='card' style='margin-top:12px'><h3>Successor rule "
                f"<span class='pill {pill}'>{html.escape(label)}</span></h3>"
                f"<p class='sub'>Watch mode checks when a standby could take over. Automatic takeover is unavailable. "
                f"{e(history_summary(now))} Projects stay on their own machines.</p></div>")
    return ("<div class='blk' id='machines' data-card='machines'><h2>Machines</h2>"
            + (f"<p class='sub' style='margin-top:-4px'>{intro}</p>" if intro else "")
            + ((slot or NO_SLOT)("machines") if owner and btn else "")
            + "<div class='mgrid'>" + "".join(cards) + "</div>" + succ + "<p class='sub'>These numbers are for each whole machine, everyone "
            "together. Your own use is on the Account tab.</p></div>")
