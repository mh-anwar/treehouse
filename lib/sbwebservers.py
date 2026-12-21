"""The Servers tab (lib/sharedbox-web): a person's servers and the group's, what's running, what finished agent sessions
left behind, server logs, and the owner's All running tab."""

import html
import json
import os
import re
import time

import sbcommon as sb
import sbrunning
import sbwebcore as core
from sbwebassets import SRV_JS
from sbwebcore import CFG, PUBLIC, SERVER_RE, box_ip, here_name
from sbwebhtml import NO_SLOT, ago_text, ask, hidden, plural, size, tok_of
from sbwebstats import friend_limits, mem_limit
from sbwebmachines import box_summary

RUN_SHOWN = 8           # rows before "N more"
RUN_OLD = 86400         # up this long with RUN_OLD_MEM or more: flagged, it may be forgotten
RUN_OLD_MEM = 200 << 20
RUN_STOP_TEXT = {
    "containers": "{name}{parts} stops. Apps that use it stop working until it's started again. Its data is kept, and "
                  "it stays off, even after the machine restarts, until someone starts it.",
    "server": "{name} stops and its link stops working. Its files are kept, and it stays off, even after the machine "
              "restarts, until it's started again under Servers.",
    "unit": "{name} stops, and anything running inside it ends now. Unsaved work in it is lost.",
    "t3": "T3 stops. Open chats disconnect and an agent that's working right now stops. T3 starts again the next "
          "time it's opened.",
}
# the same, when the owner stops someone else's from the All running tab: say whose it is first
RUN_STOP_OTHER = {
    "containers": "This is {user}'s {what} {name}{parts}. It stops for {user} and anyone using it, apps that use it "
                  "stop working, its data is kept, and it stays off (even after the machine restarts) until {user} "
                  "starts it again.",
    "server": "This is {user}'s server {name}. Its link stops working for everyone using it, and it stays off "
              "(even after the machine restarts) until {user} starts it again.",
    "unit": "This is {user}'s {what} {name}. Anything running inside it ends now, and unsaved work in it is lost.",
    "t3": "This is {user}'s T3. Their open chats disconnect and any agent working for them right now stops. "
          "It starts again the next time they open T3.",
}


def stop_text(it, user=None, viewer=None):
    """(what happens, needs force) for one Running item's Stop, said in full before it runs."""
    kind = str(it.get("kind") or "")
    label = sbrunning.KIND_LABEL.get(kind, kind.title())
    nm = sb.printable(str(it.get("name") or "?"))[:60]
    m = re.search(r"(\d+) containers", str(it.get("detail") or ""))
    parts = f" (all {m.group(1)} of its containers)" if m else ""
    mine = user is None or user == viewer
    msg = (RUN_STOP_TEXT if mine else RUN_STOP_OTHER)[it.get("stop")].format(
        name=nm, user=user, what=(label or "item").lower(), parts=parts)
    if it.get("keep"):
        msg += (" It's protected from automatic stops" + ("" if mine else f" ({user} marked it keep running)")
                + ", so stop it only if " + ("you're sure." if mine else f"{user} agreed."))
    return msg, bool(it.get("keep"))


def oom_notes(name, days=2):
    """What the machine stopped for this account when memory ran out (root's oom.jsonl, from the janitor tick)."""
    out = []
    try:
        with open(os.path.join(sb.STATE_DIR, "oom.jsonl")) as f:
            for line in f.readlines()[-300:]:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("user") == name and float(r.get("ts") or 0) > time.time() - days * 86400:
                    out.append(r)
    except OSError:
        pass
    return out[-3:]


def run_rows(items, btn=None, user=None, viewer=None):
    """<li> rows for the Running card. btn=None: read-only. user: whose items these are, on the owner's All running
    tab (Stop then asks naming them when it isn't the viewer's own, and T3 Code gets a Stop there)."""
    e = html.escape
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "")
        age = it.get("age") if isinstance(it.get("age"), (int, float)) else None
        mem = int(it.get("mem") or 0)
        label = sbrunning.KIND_LABEL.get(kind, kind.title())
        old = age is not None and age >= RUN_OLD and mem >= RUN_OLD_MEM and kind in ("database", "container", "terminal", "app")
        nm = sb.printable(str(it.get("name") or "?"))[:80]
        pills = (f'<span class="pill warn">running {e(sbrunning.ago(age))}</span>' if old else
                 f'<span class="pill">{e(label)}</span>')
        if it.get("keep"):
            pills += '<span class="pill ok">Protected from automatic stops</span>'
        about = sb.printable(str(it.get("about") or ""))[:160]
        if about:
            sub_txt = e(about)
        elif it.get("exec"):
            sub_txt = ("No description yet. Started with <code>"
                       + e(sb.printable(str(it["exec"]).split("/")[-1] if " " not in str(it["exec"]).split("/")[-1]
                                        else str(it["exec"]))[:90]) + "</code>")
        else:
            sub_txt = e(sb.printable(str(it.get("detail") or ""))[:120])
        if old:
            sub_txt = f"{e(label)} · " + sub_txt
        if not about and it.get("exec") and kind == "server" and (user is None or user == viewer):
            sub_txt += " · <a href='/_box/me?tab=servers#servers'>Add one</a>"
        cpu = sbrunning.cpu_avg({"age": age, "cpu_usec": it.get("cpu_usec") or 0}) if age else 0
        act = ""
        stop = it.get("stop")
        can = btn and stop in RUN_STOP_TEXT and sbrunning.KEY_RE.match(str(it.get("key") or "")) \
            and (stop != "t3" or user is not None)
        if can:
            msg, force = stop_text(it, user, viewer)
            extra = "<input type='hidden' name='force' value='1'>" if force else ""
            if user is not None:
                extra += f"<input type='hidden' name='user' value='{e(user)}'>"
            act = ask(btn, "running-stop-any" if user is not None else "running-stop", "Stop", e(msg),
                      str(it["key"]), extra, go="Stop anyway" if force else f"Stop {nm[:40]}")
        elif btn and kind == "agent":
            act = "<span class='sub'>Ends when you close its chat in T3</span>"
        elif btn and stop == "t3":
            act = "<span class='sub'>Runs while you use T3</span>"
        rows.append(f'<li class="{"bg" if kind == "background" else ""}"><div class="nm"><b>'
                    f'{e(nm)}</b>{pills if kind != "background" else ""}'
                    f'<div class="sub">{sub_txt}</div></div>'
                    f'<div class="num">{e(size(mem))}<span class="sub">'
                    + (f"running {e(sbrunning.ago(age))}" + (f" · {cpu:g}% CPU" if cpu >= 0.1 else "") if age else "&nbsp;")
                    + "</span></div>" + (f'<div class="act">{act}</div>' if btn else "") + "</li>")
    return rows


def running_section(name, rec, st, btn, slot=None):
    """Everything running for this account (containers, databases, servers, agents, terminals), biggest first,
    with Stop buttons; from `box _portal status` (it runs as the account, so container names are there).
    What a Stop did shows at the top of this card (slot)."""
    e = html.escape
    items = st.get("running")
    out = ["<div class='blk' id='running' data-card='running'><h2>Running for you</h2><section class='sec'>",
           (slot or NO_SLOT)("running")]
    lim = friend_limits(rec) if rec and rec.get("uid") is not None else {"mem_low": None, "mem_max": None}
    for k in oom_notes(name):
        when = time.strftime("%a %H:%M", time.localtime(float(k.get("ts") or 0)))
        out.append(f"<p class='warnline' style='margin:0 0 12px'>{e(when)}: this machine ran out of memory and stopped "
                   f"{e(sb.printable(str(k.get('what') or 'something'))[:100])} so everything else kept running. "
                   "Start it again if you still need it.</p>")
    if items is None:
        out.append("<p class='mut' style='margin:0'>Couldn't load this just now. Refresh in a minute.</p></section></div>")
        return "".join(out)
    if not items:
        out.append("<p class='mut' style='margin:0'>Nothing running right now.</p></section></div>")
        return "".join(out)
    total = sum(int(i.get("mem") or 0) for i in items if isinstance(i, dict))
    mx, low = mem_limit(lim) if lim.get("mem_max") else None, lim.get("mem_low")
    out.append(f"<p class='sub' style='margin:0 0 14px'>Your programs use {e(size(total))} of memory"
               + (f". You always get {e(size(low))}, and up to {e(size(mx))} when the machine has room" if low and mx else "")
               + ". Databases and containers keep running until someone stops them, so stop what you don't use."
               "</p>")
    main = [i for i in items if isinstance(i, dict) and i.get("kind") != "background"]
    bg = [i for i in items if isinstance(i, dict) and i.get("kind") == "background"]
    shown, rest = main[:RUN_SHOWN], main[RUN_SHOWN:] + bg
    out.append("<ul class='run'>" + "".join(run_rows(shown, btn)) + "</ul>")
    if rest:
        out.append(f"<details class='run-more'><summary>Show {len(rest)} more</summary><ul class='run'>"
                   + "".join(run_rows(rest, btn)) + "</ul></details>")
    out.append("<p class='sub' style='margin:14px 0 0'>Your agent can list and stop these for you too.</p>"
               "</section></div>")
    return "".join(out)


def cleanup_mode_text(mode, hackathon):
    if mode == "off":
        return "Cleanup is off on this machine."
    if mode == "act" and hackathon:
        return "During hackathon mode nothing is stopped by itself; this is only what it would do."
    if mode == "act":
        return ("What a finished agent session left behind is stopped by itself once nobody used it for a while. "
                "Everything else here is only shown.")
    return "For now this only reports what it finds: nothing is stopped by itself."


def cleanup_section(st, btn, slot=None):
    """This account's cleanup findings (lib/sbsweep.py, via `box _portal status`): programs finished agent sessions
    left running, test containers whose command is gone, stuck checks. Shown only when there is something; each
    row says why, Keep (never stop it) and Stop (asks first)."""
    e = html.escape
    v = st.get("sweep") if isinstance(st.get("sweep"), dict) else {}
    items = [i for i in v.get("items") or [] if isinstance(i, dict) and re.fullmatch(r"[0-9a-f]{8}", str(i.get("id")))]
    done = [d for d in v.get("done") or [] if isinstance(d, dict) and d.get("done")
            and time.time() - float(d.get("ts") or 0) < 86400]
    if not items and not done:
        return ""
    acting = v.get("mode") == "act" and not v.get("hackathon")
    out = ["<div class='blk' id='cleanup' data-card='cleanup'><h2>Left behind</h2><section class='sec'>",
           (slot or NO_SLOT)("cleanup"),
           f"<p class='sub' style='margin:0 0 14px'>{e(cleanup_mode_text(str(v.get('mode') or 'report'), bool(v.get('hackathon'))))}</p>"]
    rows = []
    for it in sorted(items, key=lambda i: (i.get("verdict") != "auto", -int(i.get("mem") or 0))):
        auto = it.get("verdict") == "auto"
        left = int(it.get("in") or 0)
        if auto:
            when = ("now" if not left else f"in {sbrunning.ago(left)}")
            pill = f'<span class="pill warn">{"Stops" if acting else "Would stop"} {e(when)}</span>'
        else:
            pill = '<span class="pill">Worth a look</span>'
        acts, n = "", 0
        if btn:
            if auto or it.get("rule") == "job-container":
                n += 1
                acts += btn("janitor-item", "Keep it", it["id"], small=True, primary=False,
                            extra="<input type='hidden' name='op' value='keep'>")
            if it.get("rule") != "deleted-open":
                n += 1
                acts += ask(btn, "janitor-item", "Stop", e("Stops it now. " + sb.printable(str(it.get("why") or ""))[:200]),
                            it["id"], "<input type='hidden' name='op' value='stop'>", go="Stop it")
        mem = int(it.get("mem") or 0)
        sub_txt = e(sb.printable(str(it.get("why") or ""))[:240])  # it names the ports already
        rows.append(f"<li><div class='nm'><b>{e(sb.printable(str(it.get('what') or '?'))[:120])}</b>{pill}"
                    f"<div class='sub'>{sub_txt}</div></div><div class='num'>{e(size(mem)) if mem else '&nbsp;'}"
                    "<span class='sub'>&nbsp;</span></div>" + (f"<div class='act{' two' if n > 1 else ''}'>{acts}</div>"
                       if btn else "") + "</li>")
    if rows:
        out.append("<ul class='run'>" + "".join(rows) + "</ul>")
    if done:
        freed = sum(int(d.get("mem") or 0) for d in done)
        out.append(f"<p class='sub' style='margin:14px 0 0'>Stopped in the last day: {len(done)}"
                   + (f", {e(size(freed))} of memory freed" if freed else "") + ".</p>")
    out.append("<p class='sub' style='margin:14px 0 0'>Your agent sees this list too and never stops anything unless "
               "you ask.</p></section></div>")
    return "".join(out)


def running_all_section(ip, who, btn=None, viewer=None, slot=None):
    """The owner's All running tab: what every account on the machine runs (root collects it, with container names),
    with Stop buttons. Stopping someone else's thing, or any T3 Code, first says whose it is and what happens; a
    keep-running server asks a second time. The result shows at the top of this card."""
    e = html.escape
    res = core.portal_call(ip, who, "running-all")
    head = ("<div class='blk' id='running-all' data-card='running-all'><h2>Running on this machine</h2>"
            "<section class='sec runall'>" + (slot or NO_SLOT)("running-all"))
    if not res.get("ok"):
        return head + f"<p class='err'>Couldn't load what's running: {e(str(res.get('error') or 'no answer'))}</p></section></div>"
    accts = [a for a in res.get("accounts") or [] if isinstance(a, dict)]
    total = sum(int(a.get("mem") or 0) for a in accts)
    whole = box_summary()
    out = [head, f"<p class='sub' style='margin:0 0 16px'>People's programs use {e(size(total))} of memory "
           f"({'1 account' if len(accts) == 1 else f'{len(accts)} accounts'})"
           + (f"; the whole machine has {e(size(whole.get('mem_used_b') or 0))} of {e(size(whole['mem_total_b']))} in "
              "use, the rest is the system itself" if whole.get("mem_total_b") else "") + ". "
           "Every Stop says whose it is and what will happen before it does anything.</p>"]
    for a in accts:
        user = sb.printable(str(a.get("user")))[:40]
        items = [i for i in a.get("items") or [] if isinstance(i, dict) and i.get("kind") != "background"]
        mem = int(a.get("mem") or 0)
        out.append(f"<h3>{e(user)}{' (you)' if user == viewer else ''}"
                   + (f"<span class='sub'>{e(size(mem))}</span>" if mem else "") + "</h3>")
        if not items:
            out.append("<p class='mut' style='margin:0'>Nothing running.</p>")
            continue
        out.append("<ul class='run'>" + "".join(run_rows(items[:RUN_SHOWN], btn, user, viewer)) + "</ul>")
        if len(items) > RUN_SHOWN:
            out.append(f"<details class='run-more'><summary>Show {len(items) - RUN_SHOWN} more</summary><ul class='run'>"
                       + "".join(run_rows(items[RUN_SHOWN:], btn, user, viewer)) + "</ul></details>")
    out.append("<p class='sub' style='margin:14px 0 0'>Agent sessions have no Stop button: they end when their chat "
               "ends, and stopping one here would lose the work it hasn't saved.</p>")
    out.append("</section></div>")
    return "".join(out)


SRV_OLD = 7 * 86400  # running this long since it was made: near the top of "Worth a look first"
SRV_FILTERS = (("all", "All"), ("running", "Running"), ("stopped", "Stopped"), ("failed", "Errors"),
               ("hackathon", "Made in a hackathon"), ("nodesc", "No description"))
SRV_SORTS = (("look", "Worth a look first"), ("mem", "Most memory"), ("old", "Oldest"), ("new", "Newest"),
             ("name", "Name"))


def hackathon_periods(now=None):
    """[(start, end)] when hackathon mode was on, from the activity log (an open one ends now)."""
    out, start = [], None
    for ev in sb.recent_events(20000):
        k, ts = ev.get("kind"), ev.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        if k == "hackathon_on" and start is None:
            start = ts
        elif k == "hackathon_off" and start is not None:
            out.append((start, ts))
            start = None
    if start is not None:
        out.append((start, now or time.time()))
    return out


def server_facts(s, running, periods, now=None):
    """What the Servers tab sorts and filters on, for one server: state group, made (ts), memory, made in a
    hackathon, described, and its "worth a look" rank (lower = nearer the top)."""
    now = now or time.time()
    try:
        made = time.mktime(time.strptime(str(s.get("created") or ""), "%Y-%m-%d %H:%M"))
    except ValueError:
        made = 0
    it = running.get(str(s.get("name")))
    mem = int((it or {}).get("mem") or 0)
    if not made and it and isinstance(it.get("age"), (int, float)):
        made = now - it["age"]  # no record of when it was made: running since is the best guess
    stt = str(s.get("state") or "")
    group = "running" if stt == "running" else "failed" if stt == "failed" else "stopped"
    hack = bool(made) and any(a <= made <= b for a, b in periods)
    old = group == "running" and made and now - made >= SRV_OLD
    rank = (0 if group == "running" and hack else 1 if old else 2 if group == "failed" else
            3 if group == "running" else 4 if hack else 5)
    return {"group": group, "made": int(made), "mem": mem, "hack": hack, "desc": bool(s.get("about")),
            "rank": rank}


def servers_section(st, shared, btn, base="", own_public=True, slot=None):
    """Your own `box serve` servers and the group's shared ones (two cards), with start/stop/restart and logs.
    own_public=False (the owner): the gate only opens friends' port blocks at /p/PORT, so no public links.
    A button's result (a notice, or the logs) shows at the top of the card it was pressed in (slot)."""
    e = html.escape
    slot = slot or NO_SLOT

    def acts(kind, s, group=False, more=""):
        n, running = s["name"], s.get("state") == "running"
        b = []
        if running:
            b.append(btn(f"{kind}-ctl", "Restart", n, '<input type="hidden" name="op" value="restart">',
                         primary=False, small=True))
            what = (f"{e(n)} stops for everyone in the group: its link stops working until someone starts it again."
                    if group else f"{e(n)} stops and its link stops working until you start it again. It stays off, "
                    "even after the machine restarts.")
            if s.get("keep") and not group:
                what += " It's protected from automatic stops, so stop it only if you're sure."
            b.append(ask(btn, f"{kind}-ctl", "Stop", what, n, '<input type="hidden" name="op" value="stop">',
                         go=f"Stop {n}"))
        else:
            b.append(btn(f"{kind}-ctl", "Start", n, '<input type="hidden" name="op" value="start">', small=True))
        b.append(btn(f"{kind}-logs", "View logs", n, primary=False, small=True))
        if kind == "serve":
            b.append(ask(btn, "serve-ctl", "Remove", f"{e(n)} stops for good and leaves this list. Its files stay "
                         "where they are" + (f" (<code>{e(sb.printable(str(s['workdir']))[:120])}</code>)"
                                             if s.get("workdir") else "") + ", so an agent can set it up again later.",
                         n, '<input type="hidden" name="op" value="rm">', go=f"Remove {n}"))
        return '<div class="acts">' + "".join(b) + more + "</div>"

    def switches(s):
        """Keep running / pause during hackathons: what it is now, then what the link next to it changes it to."""
        n = s["name"]
        keep = bool(s.get("keep"))

        def flip(what, value, label):
            return btn("serve-set", label, n, f"<input type='hidden' name='what' value='{what}'>"
                       f"<input type='hidden' name='value' value='{value}'>", link=True)
        rows = [("<b>Protected from automatic stops</b>: nothing on this machine stops it by itself, and it restarts "
                 "if it stops. " + flip("keep", "off", "Turn off")) if keep else
                ("<b>Not protected</b>: if memory runs out, the machine may stop it. " + flip("keep", "on", "Protect it"))]
        if not keep:
            pause = s.get("hackathon") == "pause"
            rows.append(("<b>Paused during hackathons</b> to free memory, then started again. "
                         + flip("hackathon", "keep", "Keep it running instead")) if pause else
                        ("<b>Keeps running during hackathons.</b> "
                         + flip("hackathon", "pause", "Pause it during hackathons")))
        return "<ul class='sw'>" + "".join(f"<li>{r}</li>" for r in rows) + "</ul>"

    def describe(kind, s):
        """No description yet: say so, and a field to add one right here."""
        n = s["name"]
        imp = ("" if kind == "shared" else
               "<label>If memory runs short</label><select name='importance'>"
               "<option value='important'>People rely on it: stop it last</option>"
               "<option value='safe-to-stop'>Safe to stop</option></select>")
        form = (f"<form method='post' action='{base}/me'>{hidden(tok_of(btn), action=kind + '-describe', key=n)}"
                f"<label for='d-{kind}-{e(n)}'>What does {e(n)} do, and who uses it?</label>"
                f"<input id='d-{kind}-{e(n)}' name='about' required minlength='12' maxlength='300' "
                "placeholder='Telegram bot for the study group'>" + imp + "<div class='cfa'><button class='sm'>Save</button>"
                "<a href='#' class='cfx' data-cancel>Cancel</a></div></form>")
        return ("<div class='sub warnline' style='margin:0'>No description yet" + (
            f'. Started with <code>{e(sb.printable(str(s["exec"]))[:120])}</code>' if s.get("exec") else "")
            + ".</div><details class='cf'><summary class='btn sm secondary' style='margin-top:6px'>Add a description"
            f"</summary><div class='cfb'>{form}</div></details>")

    def facts(s):
        """What the server is for, whose it is, and its settings, in plain words."""
        about = sb.printable(str(s.get("about") or ""))[:300]
        out = f'<div class="desc">{e(about)}</div>' if about else describe("serve", s)
        bits = []
        if not s.get("keep"):
            imp = {"important": "Important: people rely on it", "safe-to-stop": "Safe to stop if memory runs short"}.get(
                str(s.get("importance") or ""))
            if imp:
                bits.append(imp)
        if s.get("project"):
            bits.append(f"Project {e(sb.printable(str(s['project']))[:60])}")
        if s.get("by"):
            bits.append("Made by " + e(sb.printable(str(s["by"]))[:40])
                        + (f" with {e(sb.printable(str(s['agent']))[:30])}" if s.get("agent") else "")
                        + (f", {e(sb.printable(str(s['created']))[:16])}" if s.get("created") else ""))
        return out + (f'<div class="sub">{" · ".join(bits)}</div>' if bits else "") + switches(s)


    def state(s):
        stt = str(s.get("state") or "?")
        cls = "ok" if stt == "running" else "bad" if stt == "failed" else "warn" if stt in (
            "activating", "deactivating", "reloading") else ""
        return f'<span class="dot {cls}"></span>{e(stt)}'

    def link(port, public_path=None, public=True):
        """The public link (behind the same login as this page) when there's a public site, with the
        Tailscale address as secondary text; else just the Tailscale link."""
        port = str(port or "")
        if not port.isdigit():
            return ""
        u = f"http://{box_ip()}:{port}/"
        tail = f'<a href="{e(u)}" target="_blank" rel="noopener">{e(u)}</a>'
        if not PUBLIC or not public:
            return tail + (" <span class='mut'>(Tailscale)</span>" if PUBLIC else "")
        pu = f"{PUBLIC}{public_path or '/p/' + port}/"
        return (f'<a href="{e(pu)}" target="_blank" rel="noopener">{e(pu)}</a>'
                f' <span class="mut">· <a href="{e(u)}" target="_blank" rel="noopener" class="mut">private link (Tailscale)</a></span>')

    out = ["<div class='blk' id='servers' data-card='servers'><h2>Your servers</h2><section class='sec'>", slot("servers")]
    mine = st.get("servers")
    if mine is None:
        out.append("<p class='mut'>Couldn't load your servers just now.</p>")
    elif not mine:
        out.append("<p class='mut' style='margin:0'>Nothing running yet. Ask your agent to keep an app running, like "
                   "\"put my site online\". It shows up here with a link.</p>")
    else:
        now = time.time()
        running = {str(i.get("name")): i for i in st.get("running") or []
                   if isinstance(i, dict) and i.get("kind") == "server"}
        periods = hackathon_periods(now)
        rows = [(s, server_facts(s, running, periods, now)) for s in mine
                if isinstance(s, dict) and SERVER_RE.fullmatch(str(s.get("name", "")))]
        rows.sort(key=lambda r: (r[1]["rank"], r[1]["made"] or 9e9, str(r[0]["name"])))

        def why(f):
            """The short line that says why it's near the top: how long it has run, memory, a hackathon."""
            bits = []
            if f["group"] == "running" and f["made"]:
                bits.append(f"Running · made {e(ago_text(f['made']))}")
            elif f["made"]:
                bits.append(f"Made {e(ago_text(f['made']))}")
            if f["mem"]:
                bits.append(f"{e(size(f['mem']))} of memory")
            if f["hack"]:
                bits.append("<span class='pill warn'>Made during hackathon mode</span>")
            return f'<div class="sub">{" · ".join(bits)}</div>' if bits else ""

        if len(rows) > 3:
            count = {k: sum(1 for _, f in rows if k == "all" or (f["hack"] if k == "hackathon" else
                                                                  not f["desc"] if k == "nodesc" else f["group"] == k))
                     for k, _ in SRV_FILTERS}
            out.append("<div class='srvbar'><div class='seg' role='group' aria-label='Show'>" + "".join(
                f'<a href="#servers" data-sf="{k}" class="{"on" if k == "all" else ""}">{e(t)} {count[k]}</a>'
                for k, t in SRV_FILTERS if count[k] or k == "all") + "</div>"
                "<div class='seg' role='group' aria-label='Sort'>" + "".join(
                f'<a href="#servers" data-so="{k}" class="{"on" if k == "look" else ""}">{e(t)}</a>'
                for k, t in SRV_SORTS) + "</div></div>")
        out.append('<div class="srv" data-sortable>' + "".join(
            f'<div class="item" data-name="{e(str(s["name"]).lower())}" data-group="{f["group"]}" '
            f'data-made="{f["made"]}" data-mem="{f["mem"]}" data-hack="{int(f["hack"])}" '
            f'data-desc="{int(f["desc"])}" data-rank="{f["rank"]}"><div><b>{e(s["name"])}</b> <span class="sub">· '
            f'{state(s)}{" · port " + e(str(s["port"])) if s.get("port") else ""}</span>'
            + '</div>' + why(f)
            + facts(s) + f'<div class="sub">{link(s.get("port"), public=own_public)}</div>{acts("serve", s)}'
            '</div>'
            for s, f in rows) + "</div>"
            "<p class='mut' data-srv-empty hidden style='margin:0'>None of your servers match.</p>"
            f"<script>{SRV_JS}</script>")
        out.append("<p class='sub' style='margin:12px 0 0'>" + ("Only you can open these links, after signing in like on "
                   "this page." if PUBLIC and own_public else "These links work on your devices that have Tailscale "
                   "(the private network these machines use).") + "</p>")
    end = "</section></div>"
    if shared.get("unavailable"):
        return "".join(out) + end
    out.append("</section></div><div class='blk' id='shared' data-card='shared'><h2>Group servers <span class='sub' "
               "style='font-weight:400'>shared by everyone here; anyone can start or stop them</span></h2>"
               "<section class='sec'>" + slot("shared"))
    if not shared.get("ok"):
        out.append(f"<p class='mut'>Couldn't load the group's servers: {e(str(shared.get('error') or 'no answer'))}</p>")
        return "".join(out) + end
    group = [s for s in shared.get("servers") or []
             if isinstance(s, dict) and SERVER_RE.fullmatch(str(s.get("name", "")))]
    if not group:
        out.append("<p class='mut' style='margin:0'>Nothing yet. Apps and bots the whole group owns show up here, each with "
                   "a short description of what it does, and anyone can restart them. Ask your agent: \"make this a "
                   "shared server for the team\".</p>")
        return "".join(out) + end

    def who_when(by, ts):
        return (f"{e(str(by))} · {e(ago_text(ts))}" if by and ts else e(str(by or "?")))

    out.append('<div class="srv">' + "".join(
        f'<div class="item"><div><b>{e(s["name"])}</b> <span class="sub">· {state(s)}'
        f'{" · port " + e(str(s["port"])) if s.get("port") else ""}</span></div>'
        + (f'<div class="desc">{e(sb.printable(str(s["desc"]))[:300])}</div>' if s.get("desc") else describe("shared", s))
        + f'<div class="sub">{link(s.get("port"), "/s/" + s["name"], sb.cfg_bool(CFG, "SHARED_PUBLIC_LINKS"))}</div>'
        f'<div class="sub">made by {who_when(s.get("created_by"), s.get("created"))}'
        + (f'<br>last changed by {who_when(s.get("updated_by"), s.get("updated"))}' if s.get("updated_by") else "")
        + f'</div><div class="sub">Its code is in the group\'s folder <code>{e(CFG.get("SHARED_DIR") or "/srv/shared")}/{e(s["name"])}</code>; your agent can change it.'
        f'</div>{acts("shared", s, group=True)}</div>' for s in group) + "</div>")
    out.append("<p class='sub' style='margin:12px 0 0'>Everyone in the group can start, stop and restart these. "
               + ("Their links open for anyone with an account here, after signing in."
                  if PUBLIC and sb.cfg_bool(CFG, "SHARED_PUBLIC_LINKS") else
                  "Their links work from devices on Tailscale (anyone can change their code, so they stay off the "
                  "public site).") + "</p>")
    return "".join(out) + end


def logs_card(res, btn, base=""):
    """A server's last log lines, inside the server's own card: a scrollable box, scrolled to the newest line."""
    e = html.escape
    kind = "shared" if str(res.get("_view", "")).startswith("shared") else "serve"
    name = str(res.get("name") or res.get("key") or "")
    lines = [sb.printable(str(x).replace("\t", "    ")) for x in (res.get("lines") or [])][-200:]
    card = "shared" if kind == "shared" else "servers"
    bad = re.compile(r"\b(error|exception|traceback|failed|fatal|panic|refused|denied)\b", re.I)
    shown = "\n".join(f"<span class='le'>{e(x)}</span>" if bad.search(x) else e(x) for x in lines) or "(no log lines yet)"
    nerr = sum(1 for x in lines if bad.search(x))
    when = time.strftime("%a %b %-d, %H:%M %Z")
    agent = (f"Logs of my {'group server' if kind == 'shared' else 'server'} {name} on {here_name()}, last "
             f"{len(lines)} lines at {when}. Find what's wrong and fix it:\n\n" + "\n".join(lines[-80:]))
    return f"""<div class="logbox" id="logs"><h3>Logs: {e(name)}{" (group server)" if kind == "shared" else ""}</h3>
<p class="sub" style="margin:0 0 8px">Last {len(lines)} lines, fetched {e(when)}{f". {plural(nerr, 'line')} look like errors (in red)" if nerr else ""}.</p>
<pre class="logs" id="logpre" tabindex="0" aria-label="Log lines">{shown}</pre>
<textarea id="logcopy" hidden readonly>{e(agent)}</textarea>
<div class="lacts">{btn(kind + "-logs", "Refresh", name, primary=False, small=True)}
<button type="button" class="sm secondary" data-copy="logcopy">Copy these lines for your agent</button>
<a href="{base}/me?tab=servers#{card}" data-close style="font-size:13px">Close</a></div></div>
<script>(function(){{var p=document.getElementById("logpre");if(p)p.scrollTop=p.scrollHeight}})();</script>"""
