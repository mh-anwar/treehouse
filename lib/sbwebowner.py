"""The owner's cards (lib/sharedbox-web): friends and invites, hackathon mode, cleanup, and updating treehouse."""

import html
import os
import re
import time

import sbcommon as sb
import sbrunning
import sbwebstats
from sbwebcore import CF, CFG
from sbwebhtml import NO_SLOT, ago_text, ask, size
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
    return ("<div class='blk' id='cleanup-settings' data-card='cleanup-settings'><h2>Cleanup</h2><section class='sec'>"
            + (slot or NO_SLOT)("cleanup-settings") + f"<p style='margin-top:0'>{state}</p>"
            "<p class='sub'>Every 2 minutes this machine looks for programs that finished agent sessions left "
            "running (dev servers, browsers, connections, watchers), test containers whose command is gone, stuck "
            "checks and processes nobody collected. Everyone sees their own on the Servers tab. " + seen + "</p>"
            + found + done + f"<div style='margin-top:10px'>{flip}</div></section></div>")


def allowed_emails():
    """Emails Cloudflare Access lets in, as far as this machine knows without asking Cloudflare: the owners,
    every account's email and every invite's (expired invites stay allowed until the janitor drops them)."""
    out = set(sb.owner_emails(CFG))
    out |= {str(r.get("email")).strip().lower() for r in (sb.registry().get("users") or {}).values()
            if isinstance(r, dict) and r.get("email")}
    out |= {str(r.get("email")).strip().lower() for _, r in sb.gate_records("invites") if r.get("email")}
    return out


def update_section(btn, slot=None):
    """The owner's "Update treehouse" button and how the last update went."""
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
        ver = str(st.get("version") or "").removeprefix("v")
        line = (f"Version {e(ver) if ver else '<code>' + e(str(st.get('commit') or '?')[:12]) + '</code>'}, installed "
                f"{e(ago_text(st.get('finished', 0)))}.")
    else:
        line = "Installs the newest treehouse on this machine and refreshes everyone's agent rules."
    if state in ("done", "failed", "rolled_back") and st.get("warning"):   # the fetch failed: installed what was here
        line += (" <span style='color:var(--warn)'>It couldn't get the newest treehouse first, so it used the copy "
                 f"already on this machine:</span> {e(str(st['warning']))}.")
    if (CFG.get("AUTO_UPDATE") or "1").strip().lower() not in ("0", "no", "off", "false") and state != "running":
        line += (" New releases also install by themselves the night they come out, around 02:30: each is tested"
                 " first, and the version before is put back if anything fails.")
    line += (" Installing restarts the dashboard and treehouse's own services for about a minute; nobody's servers, "
             "agents or T3 stop.")
    if not (CFG.get("UPDATE_SOURCE") or "").strip():
        return ""
    return ("<div class='blk' id='update' data-card='update'><h2>Update treehouse</h2><section class='sec'>"
            + (slot or NO_SLOT)("update") + "<ul class='rows'><li><span class='d'>" + line + "</span><span class='a'>"
            + btn("self-update", "Install the latest treehouse", primary=False, small=True) + "</span></li></ul></section></div>")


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
    # -- tiles: people, invites, Cloudflare seats
    inv_dir = os.path.join(sb.GATE_DIR, "invites")
    can_read = os.access(inv_dir, os.R_OK | os.X_OK)
    open_inv = sum(1 for _, r in sb.gate_records("invites") if float(r.get("expires", 0) or 0) > now)
    active = sum(1 for r in users.values() if isinstance(r, dict) and r.get("status", "active") == "active")
    week = sum(1 for n in users if last_active(rows, n, step))
    paused = len(users) - active
    tiles = [("Friends", f"{len(users)}", f"{week} used it this week" + (f", {paused} paused" if paused else "")),
             ("Unused invite links", f"{open_inv}" if can_read else "?", "not expired yet" if can_read else
              "can't read the invite records")]
    if CF:
        limit = sb.cfg_int(CFG, "CF_SEAT_LIMIT")
        n = len(allowed_emails())
        pct = min(100, 100 * n / limit) if limit else 0
        color = "var(--bad)" if pct > 90 else "var(--warn)" if pct > 70 else "var(--acc)"
        tiles.append(("People who can sign in", f"{n}<small> of {limit}</small>",
                      f'<div class="bar"><i style="width:{pct:.1f}%;background:{color}"></i></div>'
                      f'<div class="sub" style="margin-top:6px">The most this site lets in. Cloudflare, which checks '
                      'sign-ins, is free for up to 50 people.</div>'))
    out.append('<div class="tiles">' + "".join(
        f'<div class="tile"><h3>{e(h)}</h3><div class="v">{v}</div>'
        + (sub if sub.startswith("<") else f'<div class="sub">{e(sub)}</div>') + "</div>"
        for h, v, sub in tiles) + "</div>")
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
            disk = (e(size(u["disk"])) + (f' <span class="mut">/ {e(size(u["budget"]))}</span>'
                                               if u.get("budget") else "")) if u.get("disk") is not None else "–"
            try:
                joined = time.strftime("%b %d, %Y", time.localtime(float(r.get("created"))))
            except (TypeError, ValueError):
                joined = "?"
            over = ' <span class="pill bad">over disk budget</span>' if u.get("over") else ""
            acts = ""
            if btn:
                gone = (f"{e(name)}'s account and home folder are deleted and they can't sign in any more. A copy of "
                        "their files is kept on this machine first. This can't be undone here.")
                acts = ((btn("friend-resume", "Resume", name, small=True, primary=False) if stt == "suspended" else
                         ask(btn, "friend-suspend", "Pause", f"{e(name)} can't sign in until you resume them. Their "
                             "servers, databases and agents stop now; their files and settings are kept.", name,
                             go=f"Pause {name}"))
                        + " " + ask(btn, "friend-remove", "Remove", gone, name, go=f"Remove {name}"))
            trs.append(f'<tr><td><b>{e(name)}</b>{over}'
                       f'</td><td class="mut" data-label="Email">{e(str(r.get("email") or "–"))}</td>'
                       f'<td class="num" data-label="Joined">{e(joined)}</td>'
                       f'<td data-label="Account"><span class="pill {"ok" if stt == "active" else "bad"}">{"Active" if stt == "active" else "Paused" if stt == "suspended" else e(stt)}</span></td>'
                       f'<td class="num" data-label="Disk used">{disk}</td><td data-label="Servers">{svc_html}</td>'
                       f'<td class="num" data-label="Last active">{on}</td>' + (f'<td class="fa">{acts}</td>' if btn else "") + '</tr>')
        out.append('<section class="sec"><div class="tw"><table class="fr"><thead><tr><th>Username</th><th>Email</th>'
                   '<th>Joined</th><th>Account</th><th>Disk used</th><th>Servers</th><th>Last active</th>'
                   + ('<th></th>' if btn else '') + '</tr></thead><tbody>' + "".join(trs) + "</tbody></table></div></section>")
    else:
        out.append("<p class='mut'>Nobody has joined yet.</p>")
    first = sorted(users)[0] if users else "sam"
    out.append('<p class="sub">Pause locks someone out and stops their programs but keeps everything; Resume lets '
               f'them back. To change someone\'s email, ask your agent ("change {e(first)}\'s email to ...").</p></div>')
    if btn:
        out.append("<div class='blk' id='invite' data-card='invite'><h2>Invite someone</h2><section class='sec'>"
                   + (slot or NO_SLOT)("invite")
                   + btn("invite", "Create their account", attrs=" class='inv'",
                         extra="<input type='email' name='email' placeholder='their email' required>"
                               "<input name='note' placeholder='name (optional)' maxlength='120' class='short'>")
                   + "<p class='sub' style='margin-bottom:0'>Their account is made right away and they sign in with that "
                   "email. You get a message to send them; nothing is emailed for you.</p>" + open_invites(btn)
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
    return ("<div class='blk' id='hackathon' data-card='hackathon'><h2>Hackathon mode</h2><section class='sec'>"
            + (slot or NO_SLOT)("hackathon") + f"<p style='margin-top:0'>{state}</p>"
            "<p class='sub' style='margin-bottom:4px'>For a build day. While it's on:</p>" + changes
            + "<p class='sub'>It ends by itself at the time you set.</p>"
            f"{form}<div style='margin-top:10px'>{off}</div></section></div>")
