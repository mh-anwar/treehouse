"""The owner cards (lib/sharedbox-web): friends and invites, hackathon mode, cleanup, and updating treehouse."""

import html
import os
import re
import time

import sbcommon as sb
import sbnews
import sbrunning
import sbwebstats
from sbwebcore import CF, CFG, here_name
from sbwebhtml import NO_SLOT, ago_text, ask, card_head, size
from sbwebstats import RANGES, last_active, sample_step

CLEANUP_SUMMARY = os.path.join(sb.STATE_DIR, "janitor", "summary.json")  # counts only, 0644 (sharedbox-janitor sweep)


def cleanup_settings_section(btn, slot=None):
    """Owner settings: whether the cleanup may stop leftovers by itself (sharedbox-admin janitor_set), and what it
    finds across the machine (counts per account only: summary.json never holds names of programs)."""
    e = html.escape
    cfg = sb.load_config()
    mode = str(cfg.get("JANITOR_MODE") or "report").strip().lower()
    s = sb.read_json(CLEANUP_SUMMARY, {}) or {}
    s = s if isinstance(s, dict) else {}
    rows = s.get("accounts") if isinstance(s.get("accounts"), dict) else {}
    if mode == "act":
        state = '<span class="dot ok"></span><b>Stops leftovers by itself</b>'
    elif mode == "off":
        state = '<span class="dot"></span><b>Off</b>'
    else:
        state = '<span class="dot"></span><b>Only reports</b>'
    lines = []
    for user, r in sorted(rows.items()):
        if not isinstance(r, dict):
            continue
        lines.append(f"<li><b>{e(sb.printable(user)[:32])}</b>: {int(r.get('auto') or 0)} would stop "
                     f"({int(r.get('ready') or 0)} ready now), {int(r.get('flag') or 0)} worth a look, "
                     f"{e(size(int(r.get('mem') or 0)))}</li>")
    seen = (f"Last look {e(sbrunning.ago(time.time() - float(s['ts'])))} ago. "
            if s.get("ts") else "It hasn't looked yet. ")
    found = ("<ul class='hkl'>" + "".join(lines) + "</ul>") if lines else \
        "<p class='sub'>Nothing left behind in any account right now.</p>"
    done = (f"<p class='sub'>Stopped in the last day: {int(s.get('done_24h') or 0)}, "
            f"{e(size(int(s.get('freed_24h') or 0)))} of memory freed.</p>") if s.get("done_24h") else ""
    flip = (btn("janitor", "Only report, never stop", small=True, primary=False,
                extra="<input type='hidden' name='op' value='report'>") if mode == "act" else
            ask(btn, "janitor", "Let it stop leftovers",
                "From the next look (within 2 minutes), what a finished agent session left running is stopped once "
                "it stayed unused for its waiting time: 30 minutes idle, or 2 hours with nobody connecting if it "
                "serves a web page. It always stops it as the account it belongs to and records it. Terminals, "
                "editors, databases, anything busy, servers on people's Servers tab and running agents are "
                "never stopped by it.", extra="<input type='hidden' name='op' value='act'>", go="Turn on stopping",
                danger=False))
    return (card_head("cleanup-settings", "Cleanup")
            + (slot or NO_SLOT)("cleanup-settings") + f"<p style='margin-top:0'>{state}</p>"
            "<p class='sub'>Looks every 2 minutes for programs that finished agent sessions left running. Everyone sees "
            "their own on the Servers tab. " + seen + "</p>"
            + found + done + f"<div style='margin-top:10px'>{flip}</div></section></div>")


def allowed_emails():
    """Emails Cloudflare Access lets in, as far as this machine knows without asking Cloudflare: the owners,
    every account's email and every invite's (expired invites stay allowed until the janitor drops them)."""
    out = set(sb.owner_emails(CFG))
    out |= {str(r.get("email")).strip().lower() for r in (sb.registry().get("users") or {}).values()
            if isinstance(r, dict) and r.get("email")}
    out |= {str(r.get("email")).strip().lower() for _, r in sb.gate_records("invites") if r.get("email")}
    return out


def withdrawn_text(st):
    """A release its makers took back: what that means for this machine."""
    w = st.get("withdrawn")
    if not isinstance(w, dict) or not w.get("tag"):
        return ""
    e, ver = html.escape, re.sub(r"^(nixos-)?v", "", str(w["tag"]))
    why = str(w.get("why") or "").strip()
    why = f" {e(why)}{'' if why.endswith(('.', '!', '?')) else '.'}" if why else ""
    if w.get("here"):
        return (f" <b>Version {e(ver)} was withdrawn.</b>{why} The best other version goes on by itself, at the latest when "
                "the next one comes out.")
    return f" Version {e(ver)} was withdrawn, so this machine doesn't install it.{why}"


def update_section(btn, slot=None):
    """The owner "Update treehouse" button and how the last update went."""
    e = html.escape
    st = sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {}
    state = st.get("state")
    if state == "running":
        line = f"Updating now (started {e(ago_text(st.get('started', 0)))})."
    elif state == "failed":
        line = f"<span style='color:var(--bad)'>The last update failed:</span> {e(str(st.get('error') or '?'))}"
    elif state == "rolled_back":
        line = (f"<span style='color:var(--bad)'>The update to <code>{e(str(st.get('failed_commit') or '?'))}</code> "
                f"failed its checks, so the version before was put back:</span> {e(str(st.get('error') or '?'))}")
    elif state == "done":
        ver = sbnews.installed(st)
        line = (f"Version {e(ver) if ver else '<code>' + e(str(st.get('commit') or '?')[:12]) + '</code>'}, installed "
                f"{e(ago_text(st.get('finished', 0)))}.")
    else:
        line = "Installs the newest treehouse on this machine and refreshes everyone's agent rules."
    line += withdrawn_text(st)
    if (CFG.get("AUTO_UPDATE") or "1").strip().lower() not in ("0", "no", "off", "false") and state != "running":
        line += (" New releases install by themselves the night they come out; if one fails its checks, the version "
                 "before is put back.")
    line += " Installing restarts this dashboard for about a minute; nobody's servers, agents or T3 stop."
    return (card_head("update", "Update treehouse")
            + (slot or NO_SLOT)("update") + "<ul class='rows'><li><span class='d'>" + line + "</span><span class='a'>"
            + btn("self-update", "Install the latest treehouse", primary=False, small=True) + "</span></li></ul>"
            + update_steps_html() + whatsnew_html(st) + "</section></div>")


def update_steps_html():
    """What the installed version still needs from somebody on this machine."""
    e = html.escape
    todo = sbnews.open_steps()
    if not todo:
        return ""
    agent = sb.problem_agent(sb.load_config())
    rows = "".join(f"<li><b>{e(d['title'])}.</b> " + (
        "An agent looks after it and asks you if it needs you." if agent else
        f"Tell any agent: do the update step {e(n)} on {e(here_name())}.") + "</li>" for n, d in todo)
    return f"<h3 style='margin:16px 0 4px'>Still needed</h3><ul class='hkl'>{rows}</ul>"


def whatsnew_html(st):
    """What the installed version changed, in the words of its release: open for a week after an update."""
    e = html.escape
    got = sbnews.changes(sbnews.installed(st), sbnews.shown(st.get("previous")))
    if not got:
        return ""
    body = "".join((f"<h3 style='margin:0'>{e(v)}</h3>" if len(got) > 1 else "") + "".join(
        (f"<b>{e(h)}</b>" if h else "") + "<ul class='hkl'>" + "".join(f"<li>{e(i)}</li>" for i in items) + "</ul>"
        for h, items in parts) for v, parts in got)
    fresh = st.get("state") == "done" and time.time() - float(st.get("finished") or 0) < 7 * 86400
    return (f"<details class='sdet'{' open' if fresh else ''}><summary class='btn sm secondary'>What changed in {e(got[0][0])}"
            f"</summary><div class='sdb'>{body}</div></details>")


def box_section(n_events=30, btn=None, slot=None, where=None):
    """Friends, invites, Cloudflare seats. Only ever rendered for the owner; read from world-readable state files
    (and the gate's invite records, which this process may read). The invite's result shows in its card (slot)."""
    e = html.escape
    now = time.time()
    out = ['<div class="blk" id="friends" data-card="friends"><h2>Friends</h2>', (slot or NO_SLOT)("friends")]
    users = sb.registry().get("users") or {}
    usage = (sb.read_json(sb.USAGE, {}) or {}).get("users") or {}
    rows = sbwebstats.metrics_tail(RANGES["7d"])
    step = sample_step(rows)
    if CF:  # the sign-in limit, only once it's close
        limit, n = sb.cfg_int(CFG, "CF_SEAT_LIMIT"), len(allowed_emails())
        if limit and n > 0.7 * limit:
            out.append(f"<p class='sub'><span class='dot warn'></span>{n} of the {limit} people this site lets in can "
                       "already sign in. Cloudflare, which checks sign-ins, is free for up to 50.</p>")
    # -- friends
    if users:
        trs = []
        for name in sorted(users):
            r = users[name] if isinstance(users[name], dict) else {}
            u = usage.get(name) or {}
            stt = str(r.get("status") or "active")
            seen = last_active(rows, name, step)
            wp = next((p for p in (where or {}).get("people") or [] if isinstance(p, dict) and p.get("user") == name), None)
            if wp and wp.get("activity") and wp["activity"] != "private":  # Who's here's own words, same everywhere
                on = (f'<span class="dot {"ok" if wp.get("active_now") else ""}"></span>'
                      f'{e(str(wp["activity"]))}')
            elif seen and now - seen < 3 * max(step, 60):
                on = '<span class="dot ok"></span>active now'
            elif seen:
                on = f'<span class="dot"></span>{e(ago_text(seen))}'
            else:
                on = '<span class="dot"></span><span class="mut">not this week</span>'
            # their own servers; "t3" is the T3 Code app treehouse runs for everyone, not something they made
            svcs = [x for x in u.get("services") or [] if isinstance(x, dict) and x.get("name") != "t3"]
            svc_html = " ".join(f'<span class="pill {"ok" if x.get("state") == "running" else ""}">'
                                f'{e(str(x.get("name") or "?"))}</span>' for x in svcs) or '<span class="mut">none</span>'
            disk = e(sb.disk_usage_text(u, size))
            if u.get("budget"):
                disk += f' <span class="mut">/ {e(size(u["budget"]))}</span>'
            try:
                joined = time.strftime("%b %d, %Y", time.localtime(float(r.get("created"))))
            except (TypeError, ValueError):
                joined = "?"
            over = ""
            if u.get("disk") is not None and not u.get("disk_stale") and u.get("over"):
                over = ' <span class="pill bad">over disk budget</span>'
            if stt != "active":
                over += f' <span class="pill warn">{"Paused" if stt == "suspended" else e(stt)}</span>'
            acts = ""
            if btn:
                gone = (f"{e(name)}'s account and home folder are deleted and they can't sign in any more. A copy of "
                        "their files is kept on this machine first. This can't be undone here.")
                acts = ((btn("friend-resume", "Resume", name, small=True, primary=False, what=name) if stt == "suspended" else
                         ask(btn, "friend-suspend", "Pause", f"{e(name)} can't sign in until you resume them. Their "
                             "servers, databases and agents stop now; their files and settings are kept.", name,
                             go=f"Pause {name}", danger=False, what=name))
                        + " " + ask(btn, "friend-remove", "Remove", gone, name, go=f"Remove {name}", what=name))
            trs.append(f'<tr><td><b>{e(name)}</b>{over}'
                       f'</td><td class="mut" data-label="Email">{e(str(r.get("email") or "–"))}</td>'
                       f'<td class="num" data-label="Joined">{e(joined)}</td>'
                       f'<td class="num" data-label="Disk used">{disk}</td><td data-label="Servers">{svc_html}</td>'
                       f'<td class="num" data-label="Last active">{on}</td>' + (f'<td class="fa">{acts}</td>' if btn else "") + '</tr>')
        out.append('<section class="sec"><div class="tw"><table class="fr"><thead><tr><th>Username</th><th>Email</th>'
                   '<th>Joined</th><th>Disk used</th><th>Servers</th><th>Last active</th>'
                   + ('<th></th>' if btn else '') + '</tr></thead><tbody>' + "".join(trs) + "</tbody></table></div></section>")
    else:
        out.append("<p class='mut'>Nobody has joined yet.</p>")
    first = sorted(users)[0] if users else "sam"
    out.append(f'<p class="sub">To change someone\'s email, ask your agent ("change {e(first)}\'s email to ...").</p></div>')
    if btn:
        out.append(card_head("invite", "Invite someone")
                   + (slot or NO_SLOT)("invite")
                   + btn("invite", "Create their account", attrs=" class='inv'",
                         extra="<input type='email' name='email' placeholder='their email' aria-label='Their email' required>"
                               "<input name='note' placeholder='name (optional)' aria-label='Their name (optional)' maxlength='120' class='short'>")
                   + "<p class='sub'>Their account is created right away. Send them the link to sign in with this "
                   "email. No invitation is sent automatically.</p>" + open_invites(btn)
                   + "</section></div>")
    return "".join(out)


def open_invites(btn):
    """Unused invite links (made with `box invite --no-create`), each with a Cancel that says what happens."""
    e = html.escape
    now = time.time()
    inv = sorted(((h, r) for h, r in sb.gate_records("invites") if float(r.get("expires", 0) or 0) > now
                  and re.fullmatch(r"[0-9a-f]{12,128}", h)), key=lambda x: -float(x[1].get("expires") or 0))
    if not inv:
        return ""
    return ("<h3 style='margin:20px 0 4px'>Invite links not used yet</h3><ul class='rows'>" + "".join(
        f"<li><span class='d'><b>{e(str(r.get('email') or 'anyone with the link'))}</b> <span class='sub'>works until "
        f"{e(time.strftime('%b %-d, %H:%M %Z', time.localtime(float(r.get('expires')))))}</span></span><span class='a'>"
        + ask(btn, "invite-revoke", "Cancel invite", f"The link stops working right away, so {e(str(r.get('email') or 'nobody'))} "
              "can't use it to join. You can invite them again later.", h, go="Cancel this invite") + "</span></li>"
        for h, r in inv[:20]) + "</ul>")


def hackathon_section(btn, slot=None, pause=None):
    """Owner settings: hackathon mode (sharedbox-admin hackathon_set: op on|off, until "YYYY-MM-DD HH:MM", users).
    pause: [{"user", "name", "about"}] the servers it would pause (root's hackathon-preview), or None if unknown."""
    e = html.escape
    cfg = sb.load_config()  # live: `box hackathon` and this form change it while we run
    until = sb.hackathon_until(cfg)
    chosen = set(u for u in re.split(r"[\s,]+", cfg.get("HACKATHON_USERS") or "") if u)
    friends = sorted(sb.friend_users())
    if until:
        state = (f'<span class="dot ok"></span><b>On</b> until {e(time.strftime("%a %b %-d, %H:%M %Z", time.localtime(until)))}'
                 + (f' · installs auto-approved for {e(", ".join(sorted(chosen)))} and you' if chosen else
                    " · installs auto-approved for you"))
    else:
        state = '<span class="dot"></span><b>Off</b>'
    cur = time.strftime("%Y-%m-%dT%H:%M", time.localtime(until)) if until else ""
    boxes = "".join(f"<label><input type='checkbox' name='hu_{e(n)}' value='1'{' checked' if n in chosen else ''}>"
                    f"{e(n)}</label>" for n in friends) or "<span class='mut'>No friends yet.</span>"
    if pause is None:
        paused = "<li>Servers whose owners allowed it are paused to free memory, and started again when it ends.</li>"
    elif pause:
        paused = ("<li>These servers pause to free memory (their owners allowed it) and start again when it ends: "
                  + ", ".join(f"<b>{e(p.get('name', '?'))}</b> ({e(p.get('user', '?'))})" for p in pause[:20]) + ".</li>")
    else:
        paused = "<li>No server pauses: nobody has allowed it for theirs.</li>"
    changes = ("<ul class='hkl'><li>Installs from the people you tick below (and you) are approved straight away, "
               "without the usual safety list, size limit or daily limit. Packages that change the machine's own security "
               "(administrator rights, remote login, firewall, kernel) are still refused.</li>"
               "<li>The nightly security restart is skipped.</li>" + paused
               + "<li>Servers marked protected, group servers and everything else keep running.</li></ul>")
    form = btn("hackathon", "Turn on hackathon mode" if not until else "Save changes", primary=not until, small=True,
               attrs=" class='hk'",
               extra="<input type='hidden' name='op' value='on'>"
                     "<label for='hk-until'>Ends at (required; your local time, at most 7 days from now)</label><div class='when'>"
                     f"<input type='datetime-local' id='hk-until' name='until' value='{cur}' required></div>"
                     "<label>Auto-approve installs from (yours always are)</label>"
                     f"<div class='grid'>{boxes}</div><p class='sub' style='margin:4px 0 0'>Risk: a package from the "
                     "official source runs with the machine administrator's rights while it installs. Tick only "
                     "people you trust with that.</p>")
    off = btn("hackathon", "Turn off hackathon mode now", primary=False, small=True,
              extra="<input type='hidden' name='op' value='off'>") if until else ""
    failed = slot and slot.card == "hackathon" and "note bad" in slot.body  # a refused time: the form stays open
    return (card_head("hackathon", "Hackathon mode")
            + (slot or NO_SLOT)("hackathon") + f"<p style='margin-top:0'>{state}</p>"
            "<p class='sub'>For a build day: installs are approved straight away, the nightly restart is skipped, and it "
            f"ends by itself.</p><div class='acts'>{off}<details class='sdet'{' open' if failed else ''}>"
            f"<summary class='btn sm secondary'>{'Change it' if until else 'Set it up'}</summary><div class='sdb'>"
            f"{changes}{form}</div></details></div></section></div>")
