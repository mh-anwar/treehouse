"""Who uses what on this machine (lib/sharedbox-web): the live sampler and the owner's Usage page on the Tailscale
address, the Usage card, and Home's Activity."""

import html
import os
import pwd
import threading
import time
from collections import deque

import sbcommon as sb
import sbwebevents
import sbwebstats
from sbwebassets import DASH_JS
from sbwebcore import CFG, here_name
from sbwebhtml import ago_text, page, size
from sbwebstats import (
    RANGES, avg, bucket, fmt_cores, friend_limits, last_val, mem_limit, nice_max, peak, private_users,
    real_disk, sample_step, spark, svg_chart, user_series)
from sbwebmachines import LEVEL, box_summary

SAMPLE_EVERY = 5
HISTORY_EVERY = 60
state_lock = threading.Lock()
live = {}       # row key -> latest sample dict
history = {}    # row key -> deque[(ts, cpu_pct, mem)]


def rows():
    """(key, label, kind, cgroup path) for every row on the dashboard."""
    out = []
    for name in sb.admin_users(CFG):
        try:
            uid = pwd.getpwnam(name).pw_uid
        except KeyError:
            continue
        out.append((name, name, "admin", sb.slice_path(uid)))
    for name, rec in sorted(sb.friend_users().items()):
        out.append((name, name, "friend", sb.slice_path(rec["uid"])))
    grp = os.path.join(sb.CGROUP_ROOT, "sharedbox.slice", "sharedbox-shared.slice")  # every group server together
    if os.path.isdir(grp):
        out.append(("group", "group servers", "group", grp))
    out.append(("system", "system services", "system", os.path.join(sb.CGROUP_ROOT, "system.slice")))
    return out


def sampler():
    prev, last_hist = {}, 0
    while True:
        now = time.time()
        snap = {}
        for key, label, kind, path in rows():
            c = sb.read_cgroup(path)
            row = {"label": label, "kind": kind, "online": c is not None}
            if c:
                p = prev.get(key)
                if p:
                    dt = c["t"] - p["t"]
                    row["cpu_pct"] = round((c["cpu_usec"] - p["cpu_usec"]) / 1e6 / dt * 100, 1)
                    row["throttled"] = c["throttled_usec"] > p["throttled_usec"]
                row.update({k: c[k] for k in ("mem_high", "mem_max", "swap", "pids", "pids_max", "cpu_quota_cores")})
                # real use, not memory.current: that also counts page cache the kernel drops by itself
                # (system.slice showed 4.8G on a box where its programs held 0.6G)
                row["mem"] = c["mem_used"] if c.get("mem_used") is not None else c["mem"]
                row["mem_cache"] = c.get("mem_cache")
                prev[key] = c
            snap[key] = row
        hist_tick = now - last_hist >= HISTORY_EVERY
        with state_lock:
            live.clear()
            live.update(snap)
            if hist_tick:
                for key, row in snap.items():
                    h = history.setdefault(key, deque(maxlen=24 * 60))
                    h.append((int(now), row.get("cpu_pct", 0), row.get("mem", 0)))
        if hist_tick:
            last_hist = now
        time.sleep(SAMPLE_EVERY)


def api_state():
    usage = sb.read_json(sb.USAGE, {}) or {}
    reg = sb.friend_users()
    out_rows = []
    with state_lock:
        for key, row in live.items():
            r = dict(row)
            u = usage.get("users", {}).get(key)
            if u:
                r["disk"], r["budget"], r["over"] = u.get("disk"), u.get("budget"), u.get("over")
                r["services"] = u.get("services", [])
                r["pending_deletions"] = u.get("pending_deletions", [])
            if key in reg:
                lo, hi = sb.port_range(CFG, reg[key]["uid"])
                r["ports"] = f"{lo}-{hi}"
                r["status"] = reg[key].get("status", "active")
            r["history"] = list(history.get(key, []))[-180:]
            out_rows.append(r)
    tv = (sb.read_json(sb.TOOLS_JSON, {}) or {}).get("tools", {})
    events = [e for e in sb.recent_events(40) if e.get("kind") != "janitor_error"]
    box = sb.box_load()
    disk = real_disk()
    box["disk_total"], box["disk_free"] = disk if disk else (0, 0)
    return {"host": here_name(), "time": int(time.time()), "box": box, "rows": out_rows,
            "janitor_ran": usage.get("generated"), "join_mode": CFG["JOIN_MODE"], "friends": len(sb.friend_users()),
            "agents": [f"{tv[k]['label']} {tv[k]['version']}" for k in ("claude", "codex", "gemini", "antigravity",
                                                                          "opencode") if k in tv],
            "events": events[::-1]}


def dashboard():
    return page("Usage", f"""
<div id="cards" class="cards"></div>
<table><thead><tr><th>Who</th><th>CPU</th><th>CPU, last 3 hours</th><th>Memory in use</th><th>Programs</th>
<th>Disk used</th><th>Ports</th><th>Servers</th></tr></thead><tbody id="rows"></tbody></table>
<h2>Recent activity</h2><ul class="ev" id="events"></ul>
<p class="sub" id="foot"></p><script>{DASH_JS}</script>""")


def reboot_text():
    """"next reboot Wed 04:00" for the machine line, or "" when no reboot is planned."""
    rb = sb.reboot_info(sb.load_config())
    if not rb["at"]:
        return ""
    if rb["postponed"]:
        return f"restart waiting for agents to finish (by {time.strftime('%H:%M %Z', time.localtime(rb['latest']))})"
    return "next automatic restart " + time.strftime("%a %H:%M %Z", time.localtime(rb["at"]))


def you_strip(name, rec, st, btn, rng="24h", base=""):
    """The Usage card's insides: your memory/CPU/disk now, one small memory chart, one line about the machine."""
    e = html.escape
    rng = rng if rng in RANGES else "24h"
    now = time.time()
    rows = sbwebstats.metrics_tail(RANGES[rng])
    t0, t1 = now - RANGES[rng], now
    step = sample_step(rows)
    gap = max(3 * step, 2.5 * RANGES[rng] / 240)
    owner = bool((rec or {}).get("owner"))
    lim = friend_limits(rec)
    cpu, mem = user_series(rows, name, step)
    cpu_now, mem_now = last_val(cpu), last_val(mem)
    ml = mem_limit(lim)
    ncpu = os.cpu_count() or 1
    u = ((sb.read_json(sb.USAGE, {}) or {}).get("users") or {}).get(name) or {}
    budget = u.get("budget") or (None if owner else sb.cfg_int(CFG, "DISK_BUDGET_GB") << 30)
    disk = u.get("disk")

    def bar(used, cap):
        pct = min(100, 100 * (used or 0) / cap) if cap else 0
        color = "var(--bad)" if pct > 90 else "var(--warn)" if pct > 70 else "var(--acc)"
        return f'<div class="bar"><i style="width:{pct:.1f}%;background:{color}"></i></div>'

    def stat(label, v, sub):
        return f'<div class="stat"><h4>{e(label)}</h4><div class="v">{v}</div>{sub}</div>'
    guar = lim.get("mem_low")
    stats = [stat("Your memory", f"{e(size(mem_now or 0))}" + (f"<small> of {e(size(ml))}</small>" if ml else ""),
                  (bar(mem_now, ml) if ml else '<div class="sub">No limit</div>')
                  + (f'<div class="sub">{e(size(guar))} is always yours, more when the machine has room</div>'
                     if guar and ml and guar < ml else "")),
             stat("Your CPU", e(fmt_cores(cpu_now or 0, ncpu)), f'<div class="sub">Everyone shares the machine\'s {ncpu} '
                  'cores equally</div>')]
    if disk is not None or budget:
        stats.append(stat("Your disk", (e(size(disk)) if disk is not None else "<small>Counted soon</small>")
                          + (f"<small> of {e(size(budget))}</small>" if budget and disk is not None else ""),
                          bar(disk, budget) if budget and disk is not None else
                          (f'<div class="sub">You can use {e(size(budget))}. Your use is counted every 6 hours.</div>'
                           if budget else "")))
    npj = int(u.get("projects") or 0)
    stats.append(stat("Your projects", str(npj), '<div class="sub">' + ("Git projects in your home folder"
                                                                       if npj else "None yet. New T3 projects go here")
                      + "</div>"))
    out = [f'<div class="you">{"".join(stats)}</div>']
    # one small chart: memory against the limit
    if any(v is not None for _, v in mem):
        mem_b = bucket(mem, t0, t1)
        top = nice_max(peak(mem_b), ml, 256 << 20)
        head = (f'<div class="chart-h"><b>Your memory over time</b><span class="sub">highest {e(size(peak(mem)))}</span>'
                f'<span style="margin-left:auto" class="seg">'
                + "".join(f'<a href="{base}/me?tab=account&amp;range={r}#dash" class="{"on" if r == rng else ""}">'
                          f'{ {"24h": "Last day", "7d": "Last week"}.get(r, r)}</a>'
                          for r in RANGES)
                + "</span></div>")
        marks = ([(ml, f"your most {size(ml)}")] if ml else []) + (
            [(guar, f"always yours {size(guar)}")] if guar and ml and guar < ml else [])
        out.append(svg_chart([(mem_b, "b")], t0, t1, top, gap, size, marks, rng, head))
    # the whole machine in one line: the same numbers as its card on the Machines tab
    out.append(f'<div class="youx"><span class="boxline">{machine_line(base)}</span></div>')
    return "".join(out)


def machine_line(base=""):
    """"Whole machine (treebox): Normal · memory 9.6 GB of 30.5 GB · 300 GB of disk free · next restart Sun 04:00 EST",
    from box_summary(), the same numbers the Machines tab shows for this machine."""
    e = html.escape
    d = box_summary()
    cls, word = LEVEL.get(d.get("level"), ("", "Unknown"))
    bits = [f'<span class="dot {cls}"></span>Whole machine ({e(here_name())}): {word}']
    if d.get("mem_total_b"):
        bits.append(f"memory {e(size(d.get('mem_used_b') or 0))} of {e(size(d['mem_total_b']))} in use")
    disk = real_disk()
    if disk:
        bits.append(f"{e(size(disk[1]))} of {e(size(disk[0]))} disk free")
    rb = reboot_text()
    if rb:
        bits.append(e(rb))
    return " · ".join(bits) + (f' · <a href="{base}/me?tab=machines">All machines</a>' if base is not None else "")


def activity_section(name, owner=False, rng="24h", where=None):
    """Collapsed: who's around, your own activity, what happened on the machine."""
    e = html.escape
    now = time.time()
    rows = sbwebstats.metrics_tail(RANGES["24h"])
    t0, t1 = now - RANGES["24h"], now
    step = sample_step(rows)
    gap = max(3 * step, 2.5 * RANGES["24h"] / 240)
    last = rows[-1] if rows else {}
    people = []
    users = sorted(set((last.get("users") or {}).keys()) | set(sb.friend_users()) | set(sb.admin_users(CFG)))
    hidden = private_users() - {name}
    for n in users:
        if n in hidden:
            continue
        c, _ = user_series(rows, n, step)
        cb = bucket(c, t0, t1, n=120, how=avg)
        cn = last_val(c[-3:]) or 0
        seen = next((t for t, v in reversed(c) if v is not None and v >= 0.05), None)
        people.append((cn, n, cb, seen))
    people.sort(key=lambda p: (-p[0], -(p[3] or 0), p[1]))
    working = sum(1 for p in people if p[0] >= 0.05)

    def doing(cn, seen):
        if cn >= 0.05:
            return "programs busy now"
        return f"programs busy {ago_text(seen)}" if seen else "nothing running"
    out = []
    if people:
        out.append("<h3>Processor use, last 24 hours</h3><ul class='people'>" + "".join(
            f'<li><span class="dot {"ok" if cn >= 0.05 else ""}"></span><span class="n">'
            f'<b>{e(n)}</b>{" <span class=mut>(you)</span>" if n == name else ""}</span>{spark(cb, t0, t1, 2 * gap)}'
            f'<span class="c">{doing(cn, seen)}</span></li>' for cn, n, cb, seen in people) + "</ul>")
    mine = [] if owner else sbwebevents.own_events(name, n=5)
    feed = [] if owner else sbwebevents.box_feed(n=5, me=name)
    if mine:
        out.append("<h3>Your activity</h3><ul class='ev'>" + "".join(mine) + "</ul>")
    if feed:
        out.append("<h3>Recently on this machine</h3><ul class='ev'>" + "".join(feed) + "</ul>")
    if not out:
        return ""
    here = [p for p in (where or {}).get("people") or [] if isinstance(p, dict) and p.get("active_now")]
    now = (f"{len(here)} active now" if where and where.get("ok") else
           f"{working} {'person' if working == 1 else 'people'} with busy programs")
    return (f"<details class='sec' id='activity'><summary>Activity<span class='sub'>{now}</span></summary>"
            + "".join(out) + "</details>")
