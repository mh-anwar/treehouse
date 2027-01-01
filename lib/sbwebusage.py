"""Who uses what on this machine (lib/sharedbox-web): the live sampler and the owner Usage page on the Tailscale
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
from sbwebhtml import meter_color, page, size
from sbwebstats import (
    RANGES, bucket, fmt_cores, friend_limits, last_val, mem_limit, nice_max, peak, real_disk, sample_step, svg_chart,
    user_series)
from sbwebmachines import next_restart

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
                r["disk"], r["budget"] = u.get("disk"), u.get("budget")
                r["disk_stale"], r["disk_measured"] = bool(u.get("disk_stale")), u.get("disk_measured")
                r["over"] = None if r["disk_stale"] or r["disk"] is None else u.get("over")
                r["services"] = u.get("services", [])
                r["pending_deletions"] = u.get("pending_deletions", [])
            if key in reg:
                lo, hi = sb.port_range(CFG, reg[key]["uid"])
                r["ports"] = f"{lo}-{hi}"
                r["status"] = reg[key].get("status", "active")
            r["history"] = list(history.get(key, []))[-180:]
            out_rows.append(r)
    box = sb.box_load()
    disk = real_disk()
    box["disk_total"], box["disk_free"] = disk if disk else (0, 0)
    return {"host": here_name(), "time": int(time.time()), "box": box, "rows": out_rows,
            "janitor_ran": usage.get("generated")}


def dashboard():
    return page("Usage", f"""
<div id="cards" class="cards"></div>
<div class="tw" tabindex="0" role="region" aria-label="Who uses what">
<table><thead><tr><th>Who</th><th>CPU</th><th>CPU, last 3 hours</th><th>Memory in use</th><th>Programs</th>
<th>Disk used</th><th>Ports</th><th>Servers</th></tr></thead><tbody id="rows"></tbody></table></div>
<p class="sub" id="foot"></p><script>{DASH_JS}</script>""", heading="Usage")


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
        color = meter_color(pct)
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
        amount = e(sb.disk_usage_text(u, size))
        if budget and disk is not None:
            amount += f"<small> of {e(size(budget))}</small>"
        if u.get("disk_stale"):
            limit = f" You can use {e(size(budget))}." if disk is None and budget else ""
            detail = f'<div class="sub">The last disk check could not finish.{limit}</div>'
        elif budget and disk is not None:
            detail = bar(disk, budget)
        else:
            detail = (f'<div class="sub">You can use {e(size(budget))}. Your use is counted every 6 hours.</div>'
                      if budget else "")
        stats.append(stat("Your disk", amount, detail))
    npj = int(u.get("projects") or 0)
    if npj:
        stats.append(stat("Your projects", str(npj), '<div class="sub">Git projects in your home folder</div>'))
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
    rb = next_restart()
    out.append(f'<div class="youx sub">{html.escape(rb[:1].upper() + rb[1:]) + ". " if rb else ""}'
               f'<a href="{base}/me?tab=machines">The whole machine</a></div>')
    return "".join(out)


def subscriptions_section(name):
    """Subscriptions card for the Usage/Account view (hidden when 1 or fewer subscriptions are tracked)."""
    try:
        home = pwd.getpwnam(name).pw_dir
    except KeyError:
        return ""
    import sbrouter
    import sbrouterusage
    st = sbrouterusage.read_state(home)
    subs = list((st.get("subs") or {}).values())
    if len(subs) < 2:
        return ""
    now = time.time()
    starts = st.get("starts") or {}
    rows_html = []
    for s in sorted(subs, key=lambda x: str(x.get("label") or x.get("id") or "")):
        ev = sbrouter.evaluate(s, now, recent_starts=sbrouter.recent_starts_weight(starts.get(s.get("id")), now))
        pill = "ok" if ev["state"] == "ok" and ev["fits"] else "warn" if ev["state"] in ("ok", "unknown") else "bad"
        rows_html.append(f"<li><span class='pill {pill}'>{html.escape(ev['state'])}</span> "
                         f"{html.escape(sbrouter.explain_sub(ev, now))}</li>")
    on = sbrouterusage.router_enabled(CFG, home)
    succ = sbrouterusage.successor_enabled(CFG, home)
    note = ("Smart routing is on." if on else "Smart routing is off.") + (
        " Thread successor is on." if succ else " Thread successor is in report-only mode.")
    return (f"<div class='card blk' id='subscriptions'><h3>Subscriptions</h3>"
            f"<p class='note'>{html.escape(note)}</p><ul class='ev'>{''.join(rows_html)}</ul></div>")


def activity_section(name):
    """Collapsed: what this person did here lately, and what happened on the machine."""
    out = []
    for title, rows in (("Your activity", sbwebevents.own_events(name, n=5)),
                        ("Recently on this machine", sbwebevents.box_feed(n=5, me=name))):
        if rows:
            out.append(f"<h3>{title}</h3><ul class='ev'>" + "".join(rows) + "</ul>")
    return ("<details class='sec blk' id='activity'><summary>Activity</summary>" + "".join(out) + "</details>") if out else ""
