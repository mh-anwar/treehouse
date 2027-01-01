"""Whole pages of the website (lib/sharedbox-web): the dashboard and its tabs, where a button's result shows, joining,
invites, How it works. The cards come from the other sbweb modules."""

import html
import json
import os
import re
import sys
import threading
import time

import sbbackupauto
import sbcommon as sb
import sbnews
import sbrunning
import sbwebcore as core
from sbwebassets import START_JS
from sbwebcore import BRAND, CF, CFG, PUBLIC, SERVER_RE, box_ip, existing_account, here_name, many_machines, token_for
from sbwebhtml import (
    CHECK, NO_SLOT, Slot, archive_text, ask, card_head, display_names, limits_text, link_btn, notice, owner_link,
    page, plural, portal_btn, safe_url, size)
from sbwebevents import events_section
from sbwebmachines import (
    machine_added_card, machine_problems, machine_remove_card, machines_tab, power_confirm_card, power_unconfirmed_card)
from sbwebusage import activity_section, you_strip
import sbwebhistory
from sbwebservers import (
    RUN_OLD, RUN_OLD_MEM, RUN_SHOWN, RUN_STOP_TEXT, cleanup_section, logs_card, oom_notes, running_all_section,
    running_section, servers_section, stop_text)
from sbwebpeople import (
    compose_pre, inbox_section, people_section, team_section, telegram_link_card, telegram_row, telegram_setup_section)
from sbwebteam import has_teams, placements_card, team_work_card
from sbwebt3app import app_help, owner_app_details, owner_app_row, prompt_body, t3_app_elsewhere
from sbwebaccount import (
    AGY_T3, ai_accounts_section, archive_date, archive_notice, connect_section, issues_row, owner_login_rows,
    peer_card, pending_archive, projects_section, skills_section)
from sbwebowner import box_section, cleanup_settings_section, hackathon_section, update_section


def join_page(ip, who, msg=None, err=None, form=None, rng="24h", tab="", result=None, card="", pre=None):
    e = html.escape
    if not who:
        return page("Join", f"""<div class="box"><h1>Can't identify you</h1>
<p>This page only works over Tailscale. Ask the owner to share this machine with you, accept the
invite, then open <b>http://{html.escape(box_ip())}:{html.escape(str(CFG['WEB_PORT']))}/join</b>.</p></div>""")
    name, rec = existing_account(who["id"])
    if name:
        return portal_page(ip, who, name, rec, result, rng=rng, tab=tab, card=card, pre=pre)
    if CFG["JOIN_MODE"] != "open":
        return page("Join", "<div class='box'><h1>Signups are closed</h1><p>Ask the owner.</p></div>")
    if msg:
        return page("Join", f"<div class='box'>{msg}</div>")
    form = form or {}
    tok = token_for(ip, who["id"])
    return page("Join", f"""<div class="box"><h1>Join {e(BRAND)} on {e(here_name())}</h1>
<p>Hi <b>{e(who['display'])}</b> <span class="mut">({e(who['login'])}, device {e(who['node'])})</span>.
Your account is created right away.</p>
{f'<p class="err">{e(err)}</p>' if err else ''}
<form method="post" action="/join">
<input type="hidden" name="token" value="{tok}">
<label for="jn-user">Username (3–16 lowercase letters or digits)</label>
<input id="jn-user" name="username" value="{e(form.get('username', ''))}" pattern="[a-z][a-z0-9]{{2,15}}" required autocomplete="off">
<label for="jn-email">Your email (to sign in from other devices, and for important notices about your account)</label>
<input id="jn-email" name="email" type="email" value="{e(form.get('email', ''))}" required autocomplete="email">
<details{' open' if form.get('key') else ''}><summary class="mut" style="margin-top:14px;cursor:pointer">
Optional: SSH access from a terminal</summary>
<label for="jn-key">SSH public key. Skip this if you just want the web app.
Run <code>cat ~/.ssh/id_ed25519.pub</code> on your computer to get it.</label>
<textarea id="jn-key" name="key" placeholder="ssh-ed25519 AAAA... you@laptop">{e(form.get('key', ''))}</textarea></details>
<button type="submit">Create my account</button></form>
<h2>What you get</h2><ul>
<li>Your own T3: a chat app where you talk to an AI agent (Claude, ChatGPT or Gemini) and it builds things for you. It uses your own AI account.</li>
<li>{e(limits_text())}</li>
<li>A block of {e(CFG['PORT_BLOCK'])} ports for your servers, which keep running after you log out.</li>
<li>{e(archive_text())}</li>
</ul></div>""")


def features_page():
    """What a treehouse machine does, in the dashboard's own style: one column, plain headings and short text."""
    e = html.escape
    mem = str(sb.user_limits(CFG).get("MEMORY_LOW") or CFG.get("MEMORY_MAX") or "").replace("G", " GB")
    days = " and ".join({"Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday", "Thu": "Thursday", "Fri": "Friday",
                         "Sat": "Saturday", "Sun": "Sunday"}.get(d, d)
                        for d in str(CFG.get("SCHEDULED_REBOOT_DAYS") or "").replace(",", " ").split())
    ttl = CFG.get("PROJECT_TTL_DAYS", "20")
    def row(label, lead, more=""):
        return (f"<div class='frow'><div class='fl'>{label}</div><div><p class='fp'>{lead}</p>"
                + (f"<p class='fm'>{more}</p>" if more else "") + "</div></div>")
    out = [
        "<h2 class='fg'>Agents</h2><div class='flist'>",
        row("T3", "The chat app where you talk to your AI agents.",
            "Use it <a href='/_box/app'>in the browser</a>, or get the T3 app for your phone or laptop (T3 Code in the "
            "app stores): <a href='/_box/me?tab=home#app'>how to set it up</a>."),
        row("Your agents", "AI coding agents ready to use: Claude Code, Codex and opencode.",
            "They know how this machine works: group servers, restarts, limits and where files go."
            + (" Your laptop's Claude Code or Codex can work on this machine too." if core.live_ssh_host() else "")),
        row("Skills", "Extra abilities for your agent that you can turn on by asking it.",
            "For example <b>council</b> asks several AI models the same question and weighs their answers, and "
            "<b>full-send</b> lets your agent take a task all the way to a finished, merged change while you're "
            "away. Ask your agent "
            "\"which skills are there?\"."),
        row("Problem reports", "Agents note what about the machine slowed them down.",
            "A one-line note for the owner: what happened, how the agent got around it, what it cost. Never your code, "
            "files or chats. Once a week an agent goes through the notes and fixes what it can. Turn it off for your "
            "account on the Account tab."),
        "</div><h2 class='fg'>Servers</h2><div class='flist'>",
        row("Your servers", "Apps and bots that keep running around the clock.",
            "They restart if they crash, each gets a private link, and you can start, stop or protect them."),
        row("Group servers", "One shared copy of a bot or app for the whole group, always kept running."),
        row("Docker", "Docker works without asking the owner."),
        row("Projects", "Your projects live in your home folder.", "New projects you start in T3 go there too."),
        "</div><h2 class='fg'>Resources</h2><div class='flist'>",
        row("Memory and CPU", f"Everyone always gets {e(mem)} of memory and an equal share of the CPU.",
            f"When the machine has room you can use up to {e(size(sb.parse_size(sb.user_limits(CFG)['MEMORY_MAX'])))}. "
            "If memory runs out, the machine stops whatever uses the most instead of freezing (never a protected "
            "server)."),
        row("What's running", "Your Servers tab lists every container, database, server and agent you have running.",
            "With how much memory each uses, how long it's been running, and a Stop button."),
        row("System tools", "Your agent can install the programs it needs; most are approved automatically.",
            "Unusual installs are checked by the owner first."),
        "</div><h2 class='fg'>Upkeep and safety</h2><div class='flist'>",
        row("Auto updates", "Security fixes for this machine and your agents, installed for you."),
        row("Restarts", f"The machine restarts for security updates every {e(days)} night{'s' if ' and ' in days else ''}." if days
            else "The machine restarts at night for security updates.",
            "A busy agent gets up to 2 hours to finish first. Servers come back by themselves."),
        row("Automatic cleanup", "Removes old caches and leftovers so the disk never fills.",
            f"Projects nobody opened for {e(ttl)} days move to the archive (not deleted), and only once all their work "
            "is saved on GitHub."),
        "</div>", glossary_section(),
    ]
    return page("How it works", "<div class='box me'>" + "".join(out) + "</div>" + page_script(), gate=True,
                heading="How it works")


# ---------- tabs and in-place results ----------
# /_box/me is split into tabs, each its own URL (?tab=...). Everyone gets the first ones; the owner also gets the
# admin tabs, in the same bar after a divider. A button's result shows at the top of the card holding the button:
# with JavaScript the page posts with fetch and swaps that card in place (no reload, no jump to the top); without
# it, post/redirect/get comes back to the same tab with #card in the URL.

FRIEND_TABS = (("home", "Home"), ("messages", "Messages"), ("history", "History"), ("servers", "Servers"), ("machines", "Machines"),
               ("account", "Account"))
ADMIN_TABS = (("people", "Friends"), ("running", "All running"), ("settings", "Settings"),
              ("events", "Activity"))
TAB_ALIAS = {"boxes": "machines"}  # old ?tab= links (the owner-only Boxes tab became everyone's Machines tab)
# old links and bookmarks to /_box/me#something: which tab that card lives on now (the page's script moves there)
HASH_TAB = {"start": "home", "app": "home", "people": "home", "activity": "home", "needs": "home", "team-work": "home",
            "messages": "messages", "history": "history", "servers": "servers", "shared": "servers", "running": "servers", "logs": "servers", "running-all": "running",
            "account": "account", "dash": "account", "team": "account", "telegram": "account", "peers": "account",
            "archive": "account", "more": "account", "projects": "account", "skills": "account",
            "admin": "admin", "friends": "people", "invite": "people", "requests": "people", "boxes": "machines",
            "machines": "machines", "placements": "machines",
            "settings": "settings", "hackathon": "settings", "telegram-setup": "settings", "update": "settings",
            "cleanup": "servers", "cleanup-settings": "settings",
            "events": "events"}
# where each button's result goes (tab, card) when the page can't say (no JavaScript): by what was pressed
VIEW_PLACE = {"running-ctl": ("servers", "running"), "serve-ctl": ("servers", "servers"),
              "running-any": ("running", "running-all"), "serve-set": ("servers", "servers"),
              "serve-logs": ("servers", "servers"), "shared-ctl": ("servers", "shared"),
              "shared-logs": ("servers", "shared"), "msg": ("messages", "messages"), "where": ("home", "people"),
              "telegram": ("account", "account"), "peer-login": ("account", "accounts"),
              "ai-account": ("account", "accounts"), "skills": ("account", "skills"), "team": ("account", "team"),
              "restore": ("account", "archive"), "projects": ("account", "projects"), "boost": ("account", "dash"), "add-key": ("account", "more"),
              "invite": ("people", "invite"), "hackathon": ("settings", "hackathon"),
              "serve-describe": ("servers", "servers"), "shared-describe": ("servers", "shared"),
              "running-ok": ("home", "needs"), "project-keep": ("home", "needs"), "issues": ("account", "account"),
              "backup-password": ("home", "needs"),
              "friend": ("people", "friends"), "invite-revoke": ("people", "invite"),
              "telegram-setup": ("settings", "telegram-setup"), "request-update": ("settings", "update"),
              **{"machine-" + op: ("machines", "machines") for op in ("add", "cancel", "remove-ask", "remove")},
              "power": ("machines", "machines"), "power-ask": ("machines", "machines"),
              "janitor-item": ("servers", "cleanup"), "janitor": ("settings", "cleanup-settings")}
CARD_RE = re.compile(r"[a-z][a-z-]{0,30}")


def page_tabs(owner=False):
    """[(key, label)] in the tab bar: everyone's tabs, then the owner admin tabs."""
    return FRIEND_TABS + (ADMIN_TABS if owner else ())


def resolve_tab(tab, owner=False):
    """The tab to show for ?tab=: unknown or someone else's tab -> Home. "admin" and "requests" (old links to the
    owner admin area; friends' requests are handled by an agent now) -> Friends. "boxes" -> Machines."""
    if owner and tab in ("admin", "requests"):
        return "people"
    tab = TAB_ALIAS.get(tab, tab)
    return tab if tab in dict(page_tabs(owner)) else "home"


def place_of(res, owner=False):
    """(tab, card) for a button's result, from what was pressed. Logins land in the start card, except GitHub
    (an Account row) and the owner (their logins are Account rows)."""
    view, key = str((res or {}).get("_view") or ""), str((res or {}).get("key") or "")
    if view in VIEW_PLACE:
        return VIEW_PLACE[view]
    if view in ("login", "code", "check") and (key == "gh" or owner):
        return "account", "account"
    return "home", "start"


def result_place(res, form=None, owner=False):
    """(tab, card): the card the button was pressed in when the page said so (_tab/_card, sent by its script),
    else where that kind of result goes."""
    form = form or {}
    t, c = str(form.get("_tab") or ""), str(form.get("_card") or "")
    if CARD_RE.fullmatch(c) and t in dict(page_tabs(owner)):
        return t, c
    return place_of(res, owner)


def redirect_url(base, fid, tab, card):
    """Post/redirect/get without JavaScript: back to the same tab, scrolled to the card that shows the result."""
    return f"{base}/me?r={fid}&tab={tab}" + (f"#{card}" if card and CARD_RE.fullmatch(card) else "")


def result_html(res, btn, tok, base):
    """What a button's result looks like inside its card."""
    if not res:
        return ""
    view = str(res.get("_view") or "")
    if view == "telegram" and res.get("ok") and res.get("url"):
        return telegram_link_card(res, tok, base)
    if view == "peer-login" and res.get("ok"):
        return peer_card(res, tok, base)
    if view == "power-ask" and res.get("ok"):
        return power_confirm_card(res, btn)
    if view == "machine-add" and res.get("ok"):
        return machine_added_card(res)
    if view == "machine-remove-ask" and res.get("ok"):
        return machine_remove_card(res, btn)
    if view == "power" and res.get("unconfirmed"):
        return power_unconfirmed_card(res, btn)
    return portal_result(res, btn, base)


def tab_bar(base, tabs, cur, counts=None, owner=False):
    """Links styled as tabs (keyboard and back button work as usual); aria-current on the one showing."""
    e = html.escape
    counts = counts or {}
    keys = dict(tabs)
    hmap = {h: t for h, t in HASH_TAB.items() if t in keys or (owner and t == "admin")}
    out = []
    for k, label in tabs:
        if owner and k == ADMIN_TABS[0][0]:
            out.append("<span class='tsep' aria-hidden='true'></span>")
        n, cls = counts.get(k, (0, ""))
        out.append(f"<a href='{base}/me?tab={k}' data-tab='{k}'"
                   + (" class='on' aria-current='page'" if k == cur else "") + f">{e(label)}"
                   + (f"<span class='pill {cls}'>{int(n)}</span>" if n else "") + "</a>")
    return (f"<nav class='tabs' aria-label='Dashboard' data-cur='{e(cur)}' data-hash='{e(json.dumps(hmap))}'>"
            + "".join(out) + "</nav>")


def needs_items(base, msg, st, name, btn=None):
    """Home's "Needs you": new messages, servers that crashed, what the machine stopped when
    memory ran out, big things left running for days (Keep it / Stop it right here), projects about to be archived
    (Keep it). Each is (what, the buttons that answer it)."""
    e = html.escape
    out = []
    new = unread(msg)
    if new:
        out.append((f"<b>{plural(len(new), 'new message')}</b><div class='sub'>{e(str(new[0].get('title') or '')[:120])}</div>",
                    link_btn(f"{base}/me?tab=messages", "Read")))
    failed = [str(s.get("name")) for s in st.get("servers") or [] if isinstance(s, dict) and s.get("state") == "failed"
              and SERVER_RE.fullmatch(str(s.get("name", "")))]
    if failed:
        out.append((f"<b>{e(', '.join(failed[:5]))}</b> stopped because of an error",
                    link_btn(f"{base}/me?tab=servers#servers", "Open Servers")))
    for k in oom_notes(name)[-2:]:
        out.append((f"This machine ran out of memory and stopped <b>{e(sb.printable(str(k.get('what') or 'something'))[:80])}</b>",
                    link_btn(f"{base}/me?tab=servers#running", "See what's running")))
    ok_keys = set(st.get("running_ok") or ())
    for it in [i for i in st.get("running") or [] if isinstance(i, dict)][:RUN_SHOWN]:
        age = it.get("age") if isinstance(it.get("age"), (int, float)) else None
        key = str(it.get("key") or "")
        if age is not None and age >= RUN_OLD and int(it.get("mem") or 0) >= RUN_OLD_MEM \
                and it.get("kind") in ("database", "container", "terminal", "app") and key not in ok_keys:
            acts = link_btn(f"{base}/me?tab=servers#running", "See what's running")
            if btn and sbrunning.KEY_RE.match(key) and it.get("stop") in RUN_STOP_TEXT:
                msg_, force = stop_text(it)
                acts = (btn("running-ok", "Keep it", key, small=True, primary=False)
                        + ask(btn, "running-stop", "Stop it", e(msg_), key,
                              "<input type='hidden' name='force' value='1'>" if force else "",
                              go="Stop anyway" if force else "Stop it"))
            out.append((f"<b>{e(sb.printable(str(it.get('name') or '?'))[:60])}</b> has been running for "
                        f"{e(sbrunning.ago(age))} and uses {e(size(int(it.get('mem') or 0)))} of memory. Still need it? Stopping keeps "
                        "its data.",
                        acts))
            if len(out) >= 6:
                break
    for p in pending_archive(name)[:5]:
        when = archive_date(p)
        acts = (btn("project-keep", "Keep it", p["name"], small=True, primary=False) if btn else "") \
            + link_btn(f"{base}/me?tab=account#archive", "Why?")
        out.append((f"<b>{e(p['name'])}</b> hasn't been opened for {e(CFG['PROJECT_TTL_DAYS'])} days and moves to the "
                    f"archive{' ' + e(when) if when else ' soon'}. You can bring it back later.", acts))
    return out


def backup_password_item(btn):
    """The owner "Needs you", once: nobody else holds the password of this machine's own backup drive."""
    st = sb.read_json(os.path.join(sb.STATE_DIR, "backup.json"), {}) or {}
    if not (str(sb.load_config().get("BACKUP_DIR") or "").strip() and sbbackupauto.pass_untold(st)):
        return []
    return [(f"The password that opens <b>{html.escape(here_name())}</b>'s backups is only on its system drive. If that "
             "drive dies, the backups can't be opened. Keep the password in your password manager.",
             btn("backup-password", "Show the password", small=True))]


def glossary_section():
    """"What the words here mean", at the end of How it works (on Home where that page doesn't exist: the Tailscale
    address). sb.GLOSSARY, the same list `box help words` and docs/glossary.md show."""
    e = html.escape
    return ("<details class='sec blk' id='words'><summary>What the words here mean</summary><dl class='gloss'>"
            + "".join(f"<dt>{e(t)}</dt><dd>{e(d.format(machine=here_name()))}</dd>" for t, d in sb.GLOSSARY)
            + "</dl></details>")


def needs_section(items, slot=None):
    if not items and not (slot and slot.card == "needs" and slot.body):
        return ""
    return (card_head("needs", "Needs you", "sec needs")
            + (slot or NO_SLOT)("needs") + ("<ul class='rows'>" + "".join(
                f"<li><span class='d'>{d}</span><span class='a'>{a}</span></li>" for d, a in items) + "</ul>"
                if items else "<p class='mut' style='margin:0'>Nothing else needs you right now.</p>")
            + "</section></div>")


def tab_body(tab, parts, slot, fallback=""):
    """One tab's cards. A result whose card isn't on this tab still shows, at the top."""
    body = "".join(p for p in parts if p)
    if fallback and not slot.used:
        body = f"<div class='out' data-out>{fallback}</div>" + body
    return f"<div class='tabc' id='tab-{tab}'>{body}</div>"


def unread(msg):
    return [m for m in msg.get("messages") or [] if isinstance(m, dict) and m.get("id") and not m.get("read")] \
        if msg.get("ok") else []


def activity_part(name):
    try:
        return activity_section(name)
    except Exception as ex:  # noqa: BLE001
        print(f"activity: {ex!r}", file=sys.stderr, flush=True)
        return ""


def connections_card(rows, slot):
    """The Account tab's logins and settings: rows of (name, state, button)."""
    if not rows:
        return ""
    return (card_head("account", "Connections") + slot("account") + "<ul class='rows'>" + "".join(
        f"<li><span class='k'>{k}</span><span class='d'>{d}</span>" + (f"<span class='a'>{a}</span>" if a else "")
        + "</li>" for k, d, a in rows) + "</ul></section></div>")


def usage_card(name, rec, st, btn, rng, base, slot):
    try:
        return card_head("dash", "Usage") + slot("dash") + you_strip(name, rec, st, btn, rng, base) + "</section></div>"
    except Exception as ex:  # noqa: BLE001 - a bad metrics line must never take the page down
        print(f"dashboard: {ex!r}", file=sys.stderr, flush=True)
        return ""


def sign_out_line(login):
    """Who is signed in on this device, and the way out: at the end of the Account tab (and on the one-card page a new
    friend sees). Cloudflare ends its own session at this path on the app's hostname."""
    return (f"<p class='foot sub'><span>Signed in as {html.escape(login)}.</span> <a href='/cdn-cgi/access/logout'>"
            "Sign out of treehouse on this device</a></p>")


def dashboard_end(title, out, st, gate=True, tab="home"):
    """The dashboard page around its cards."""
    if st.get("ok") is False and st.get("error"):
        out.append(f"<p class='err'>{html.escape(st['error'])}</p>")
    out.append(page_script())
    return page(title, "<div class='box me'>" + "".join(out) + "</div>", gate=gate, heading=dict(page_tabs(True))[tab])


def owner_start(name, st, btn, friends):
    """The owner start card: Open T3. On a machine where no AI account is signed in yet (just installed), the three
    things to do first instead, the first one live."""
    e = html.escape
    has_t3 = CFG.get("OWNER_T3_PORT", "").strip().isdigit()
    logins = st.get("logins") or {}
    ai = [k for k in AI_LOGINS if k in logins]
    if ai and not any(logins[k]["ok"] for k in ai):
        out = [f"<h2>{e(here_name())} is ready</h2>"
               "<ol class='steps3'><li class='now'><b>Sign in with one AI account.</b> Your own Claude, ChatGPT or "
               "Google subscription; you only need one."
               "<div class='line btns'>" + "".join(btn("login", AI_VERBS[k], k, primary=not i)
                                                   for i, k in enumerate(ai)) + "</div></li>"]
        if has_t3:
            out.append("<li><b><a href='/_box/app'>Open T3</a>.</b> The chat app where you talk to your agent. Tell it "
                       "what you want; it keeps working when you close the tab.</li>")
        if not friends:
            out.append("<li><b><a href='/_box/me?tab=people#invite'>Invite a friend</a>.</b> Optional. They get their "
                       "own account on this machine.</li>")
        return "".join(out) + "</ol>"
    out = [f"<h2>Hi {e(name)}</h2>"]
    if has_t3:
        out.append('<div class="line btns"><a class="btn" href="/_box/app">Open T3</a>' + owner_app_details(st) + '</div>')
    return "".join(out)


def machine_needs(base):
    """What's wrong with the machines right now, for the owner "Needs you": one that doesn't answer (unless it was
    turned off on purpose), one that's overloaded or nearly out of disk, an update that failed."""
    e = html.escape
    out, go = [], link_btn(f"{base}/me?tab=machines", "Open Machines")
    for name, what in machine_problems():
        out.append((f"<b>{e(name)}</b> {e(what)}", go))
    upd = sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {}
    if upd.get("state") in ("failed", "rolled_back"):
        out.append(("<b>The last treehouse update didn't work.</b> "
                    + ("The version before is running." if upd["state"] == "rolled_back" else ""),
                    link_btn(f"{base}/me?tab=settings#update", "See why")))
    if not sb.problem_agent(CFG):   # with it on, an agent has them, and asks here itself
        out += [(f"<b>The last update needs a step on this machine.</b> {e(d['title'])}.",
                 link_btn(f"{base}/me?tab=settings#update", "See what to do")) for _, d in sbnews.open_steps()[:3]]
    return out


def owner_page(ip, who, name, rec, result=None, rng="24h", tab="", card="", pre=None):
    """The owner /_box/me: their own account (Home, Messages, Servers, Account) and the whole box (admin tabs)
    in one tab bar."""
    if tab == "history" and not result:
        return history_page(ip, who, pre, True)
    base = "/_box"
    tok = token_for(ip, who["id"])
    btn = portal_btn(tok, base)
    st, more_data = portal_bundle(ip, who, tab)
    shared, msg, where, tg = (more_data[k] for k in ("shared", "msg", "where", "tg"))
    view = str((result or {}).get("_view") or "")
    if result and not card:
        ptab, card = place_of(result, owner=True)
        tab = tab or ptab
    tabs = page_tabs(True)
    tab = resolve_tab(tab, True)
    res_html = result_html(result, btn, tok, base)
    slot = Slot(card, res_html)
    out = [tab_bar(base, tabs, tab, {"messages": (len(unread(msg)), "")}, owner=True)]
    parts = []
    try:
        if tab == "home":
            parts.append("<section class='start' id='start' data-card='start'>" + slot("start")
                         + owner_start(name, st, btn, bool(sb.registry().get("users"))) + "</section>")
            parts.append(hackathon_banner(name))
            parts.append(needs_section(machine_needs(base) + needs_items(base, msg, st, name, btn=btn)
                                       + backup_password_item(btn), slot))
            parts.append(team_work_card(more_data.get("work"), display_names(where)))
            parts.append(people_section(where, name, tok, base, slot))
        elif tab == "messages":
            parts.append(inbox_section(msg, where, tok, base, bool(tg.get("linked")), slot,
                                       compose_open=view == "msg" and not (result or {}).get("ok"), pre=pre))
        elif tab == "servers":
            parts.append(servers_section(st, shared, btn, base, own_public=False, slot=slot))
            parts.append(cleanup_section(st, btn, slot))
            parts.append(running_section(name, rec, st, btn, slot))
        elif tab == "machines":
            parts += [machines_tab(True, None, where, btn=btn, slot=slot), placements_card(more_data.get("work"))]
        elif tab == "account":
            logins = st.get("logins") or {}
            rows = [r for r in [owner_app_row(st, logins, btn, base)] + owner_login_rows(st, logins, btn)
                    + [telegram_row(tg, tok, base, owner=True)]
                    + ([issues_row(st, btn)] if "issues_on" in st else []) if r]
            parts.append(ai_accounts_section(st, logins, btn, tok, base, slot))
            parts.append(connections_card(rows, slot))
            parts.append(skills_section(st, tok, base, btn, slot))
            parts.append(projects_section(st, tok, base, slot))
            parts.append(usage_card(name, rec, st, btn, rng, base, slot))
            if CF:
                parts.append(sign_out_line(who.get("login", "")))
        else:
            if tab == "people":
                parts.append(box_section(btn=btn, slot=slot, where=where))
            elif tab == "running":
                parts.append(running_all_section(ip, who, btn, name, slot))
            elif tab == "settings":
                parts.append(update_section(btn, slot))
                prev = core.portal_call(ip, who, "hackathon-preview")
                parts.append(hackathon_section(btn, slot, prev.get("servers") if prev.get("ok") else None))
                parts.append(telegram_setup_section(tg, tok, base, slot))
                parts.append(cleanup_settings_section(btn, slot))
            else:
                parts.append(events_section())
    except Exception as ex:  # noqa: BLE001
        print(f"owner {tab}: {ex!r}", file=sys.stderr, flush=True)
        parts.append("<p class='err'>Couldn't load this part of the page.</p>")
    out.append(tab_body(tab, parts, slot, res_html))
    return dashboard_end("Owner dashboard", out, st, tab=tab)


def page_script():
    """The dashboard's one script: copy buttons, spinners, in-place results, tabs. The page works without it."""
    fail = notice("Couldn't reach this machine. Check your connection, then reload the page: you may have to sign in again.", "bad")
    return f"<script>window.SB_FAIL={json.dumps(fail).replace('</', '<\\/')};{START_JS}</script>"


def portal_bundle(ip, who, tab=""):
    """Root's answers for one page view, fetched at once: status (the slow one), shared servers, inbox,
    who's here and Telegram. A missing answer becomes {"ok": False}; the page still renders."""
    calls = {"shared": ("shared-ls", {}), "msg": ("msg", {"op": "inbox"}), "where": ("where", {"op": "list"}),
             "tg": ("telegram", {"op": "status"}), "team": ("team", {"op": "list"})}
    if resolve_tab(tab) in ("home", "machines") and has_teams():     # the two tabs that show it
        calls["work"] = ("team-work", {})
    got = {}

    def one(k, action, kw):
        got[k] = core.portal_call(ip, who, action, **kw)
    ths = [threading.Thread(target=one, args=(k, a, kw), daemon=True) for k, (a, kw) in calls.items()]
    for t in ths:
        t.start()
    st = core.portal_call(ip, who, "status")
    deadline = time.time() + 35
    for t in ths:
        t.join(max(0, deadline - time.time()))
    return st, {k: dict(got.get(k) or {"ok": False, "error": "no answer in time"}) for k in calls}


def page_query(q, who_id=""):
    """What the address asks a tab for, beyond which tab: a message started for someone (Messages), a search or a chat
    (History). q: parse_qs; who_id: whose search words may be looked up."""
    return dict(compose_pre(q), history=sbwebhistory.query(q, who_id))


def history_page(ip, who, pre, owner):
    """The History tab on its own: it needs none of the slow status calls the other tabs share."""
    gate = bool(who.get("cf_jwt"))
    base = "/_box" if gate or owner else ""
    h = (pre or {}).get("history") or sbwebhistory.query({})
    got = {}
    th = threading.Thread(target=lambda: got.update(core.portal_call(ip, who, "msg", op="inbox")), daemon=True)
    th.start()
    res = core.portal_call(ip, who, "history", **{k: v for k, v in h.items() if v and k not in ("w", "lost")})
    th.join(5)
    bar = tab_bar(base, page_tabs(owner), "history", {"messages": (len(unread(dict(got))), "")}, owner=owner)
    try:
        body = sbwebhistory.history_section(h, res, base, gate, token_for(ip, who["id"]))
    except Exception as ex:  # noqa: BLE001
        print(f"history: {type(ex).__name__}", file=sys.stderr, flush=True)  # never the text: it is someone's chat
        body = "<p class='err'>Couldn't load this part of the page.</p>"
    return dashboard_end("Owner dashboard" if owner else "My dashboard", [bar, f"<div class='tabc' id='tab-history'>{body}</div>"],
                         {}, gate or owner, "history")


def hackathon_banner(me):
    """Friends see when hackathon mode is on (and whether their package requests are open)."""
    e = html.escape
    try:
        cfg = sb.load_config()
        until = sb.hackathon_until(cfg)
    except Exception:  # noqa: BLE001
        return ""
    if not until:
        return ""
    chosen = set(u for u in re.split(r"[\s,]+", cfg.get("HACKATHON_USERS") or "") if u)
    when = time.strftime("%a %H:%M", time.localtime(until))
    extra = (" Programs your agent asks to install are approved straight away." if me in chosen else "")
    return (f"<div class='note hk-on' role='status'><span class='ic' aria-hidden='true'></span><p><b>Hackathon mode</b> "
            f"is on until {e(when)}.{extra} Group servers, messages and statuses here keep the team up to date.</p></div>")


AI_LOGINS = ("claude", "codex", "antigravity")
AI_VERBS = {"claude": "Sign in with Claude", "codex": "Sign in with ChatGPT",
            "antigravity": "Sign in with Google Gemini"}
NEW_FRIEND = 7 * 86400  # the start card shows its three steps for this long after someone joined


def is_new(rec):
    try:
        return time.time() - float((rec or {}).get("created")) < NEW_FRIEND
    except (TypeError, ValueError):
        return False


def start_card(name, st, btn, base, gate, welcome=False, res=None, new=True):
    """(the card, its state): the friend's start card, the page's one main button. res: a button's result to show in
    it. States: S0 no T3 here, S1 not signed in to an AI yet, S2 ready, S3 the T3 app is connected too.
    new: they joined lately, so S2 still lists the three steps."""
    e = html.escape
    res = res or {}
    logins, t3 = st.get("logins") or {}, st.get("t3")
    ai = [k for k in AI_LOGINS if k in logins]
    ai_ok = any(logins[k]["ok"] for k in ai)
    app_set = bool(t3 and t3.get("app"))  # the T3 app on a laptop really connected (a session labelled for it)
    if not t3:
        state = "S0"
    elif not ai_ok:
        state = "S1"
    elif app_set:
        state = "S3"
    else:
        state = "S2"
    # behind the public gate, T3 is a plain link: the gate pairs the browser by itself if it has to
    if CF and gate:
        def open_t3(label, small=False):
            return f"<a href='/_box/app'>{e(label)}</a>" if small else f"<a class='btn' href='/_box/app'>{e(label)}</a>"
    else:
        def open_t3(label, small=False):
            return btn("t3", label, link=small)
    busy = ("<div id='start-busy' hidden>" + notice("Waking up T3. This can take a minute.", "busy") + "</div>")
    sc = []
    if res.get("ok") and res.get("app_prompt"):
        sc.append(prompt_body(res, btn))
    elif res.get("ok") and not res.get("done") and not res.get("pair_url") \
            and (res.get("url") or res.get("code") or res.get("paste")):
        sc.append(portal_result(res, btn, base))  # a login in progress: its steps are the card
    else:
        if res:
            sc.append(f"<div class='out' data-out>{portal_result(res, btn, base)}</div>")
        if state == "S0":
            sc.append("<h2>T3 isn't set up on this machine yet</h2>"
                      "<p>T3 is the app where you chat with your AI agent. " + owner_link(base, "T3 isn't set up for me")
                      + " so they can add it; everything else "
                      "on this page still works.</p>")
        elif state == "S1" and not ai:
            sc.append(f"<h2>{'Welcome, ' + e(name) if welcome else 'Almost ready'}</h2>"
                      "<p>No AI coding agents are installed on this machine yet. "
                      + owner_link(base, "No AI agents are installed") + " so they can install them.</p>")
        elif state == "S1":  # brand new: three steps, the first one live
            first = ai[0]
            others = "".join(btn("login", AI_VERBS[k], k, primary=False) for k in ai[1:])
            sc.append(f"<h2>{'Welcome, ' + e(name) if welcome else 'Get started'}</h2>"
                      "<p class='sub'>Three steps, about two minutes.</p><ol class='steps3'>"
                      "<li class='now'><b>Sign in with one AI account.</b> You only need one. It's your own Claude, "
                      "ChatGPT or Google subscription, and that company bills you for it, not treehouse. No "
                      "subscription yet? A paid plan such as Claude Pro or ChatGPT Plus works."
                      f"<div class='line btns'>{btn('login', AI_VERBS[first], first)}{others}</div>"
                      + ("<p class='sub'>Google Gemini works through Antigravity, Google's coding agent.</p>"
                         if "antigravity" in ai else "") + "</li>"
                      "<li><b>Open T3.</b> T3 is the chat app where you talk to your AI agent. It opens in this "
                      "browser.</li>"
                      "<li><b>Start a chat.</b> Tell your agent what you want, like \"make a website for my club\". "
                      "It keeps working on this machine when you close the tab.</li></ol>")
        else:  # S2, S3: T3 in this browser; the T3 app and laptop setup are tucked under Advanced
            t3c = logins.get("t3connect")
            linked = bool(t3c and t3c.get("ok"))
            if linked:
                need = any(v.get("ssh") and (v.get("logins") or {}).get("t3connect") is not True
                           for v in (st.get("boxes") or {}).values() if isinstance(v, dict))
                more = btn("peer-login", "Set it up there too", "t3connect", primary=False, small=True) if need else ""
                app = (f"<details class='appd' id='app'><summary class='btn secondary'>Use the T3 app</summary>"
                       f"{app_help(more)}</details>")
            else:
                app = ""
            main = (f"<div class='line btns'>{open_t3('Open T3')}{app}</div>" + busy
                    + ("<p class='sub'>T3 is asleep. It wakes when you open it.</p>"
                       if t3 and t3.get("running") is False else ""))
            if state == "S2" and (new or welcome):
                sc.append(f"<h2>{'Welcome, ' + e(name) if welcome else 'Open T3'}</h2><ol class='steps3'>"
                          f"<li class='done'>{CHECK}<b>Signed in with your AI account.</b> <span class='sub'>Change "
                          f"it on the <a href='{base}/me?tab=account#accounts'>Account</a> tab.</span></li>"
                          "<li class='now'><b>Open T3.</b> T3 is the chat app where you talk to your AI agent." + main
                          + "</li><li><b>Start a chat.</b> Tell your agent what you want, like \"make a website for my "
                          "club\". It keeps working on this machine when you close the tab.</li></ol>")
            else:
                sc.append(f"<h2>Hi {e(name)}</h2><p>T3 is the chat app where you talk to your AI agent.</p>" + main)
            adv = []
            if t3c and not linked:  # the first press signs them in to their T3 account; then the app finds the machine
                adv.append("<p><b>The T3 app on your phone or laptop.</b> Sign in to a T3 account once and the app "
                           f"finds {e(here_name())} by itself, from anywhere.</p><div class='line'>"
                           + btn("login", "Set up the T3 app", "t3connect", primary=False, small=True) + "</div>")
            if not linked:
                adv.append("<p><b>Your laptop's own AI agent</b> (Claude Code or Codex) can set up the T3 desktop app "
                           + ("on all your machines at once " if many_machines() else "")
                           + "for you over Tailscale, a private network app. " + (
                               "Setting up another laptop? " if state == "S3" else "")
                           + btn("t3prompt", "Get new setup instructions" if state == "S3" else "Get setup instructions",
                                 link=True, attrs=" data-busy='1'") + "</p>")
            if adv:
                sc.append("<details class='byhand adv' id='adv'><summary>Advanced (optional): the T3 app, your laptop"
                          "</summary>" + "".join(adv) + "</details>")
    return "<section class='start' id='start' data-card='start'>" + "".join(sc) + "</section>", state


def portal_page(ip, who, name, rec, result=None, welcome=False, rng="24h", tab="", card="", pre=None):
    """The friend's home page, in tabs: Home (the start card: log in to an AI, then open T3; what needs you;
    who's here), Messages, Servers (yours, the group's, what's running) and Account (logins, phone alerts,
    teammates, projects, usage, more options). Brand-new people see only the start card. No terminal anywhere.
    `card`: the card a button's result shows in (see result_place)."""
    if who.get("owner"):
        return owner_page(ip, who, name, rec, result, rng, tab, card, pre)
    if tab == "history" and not result:
        return history_page(ip, who, pre, False)
    e = html.escape
    tok = token_for(ip, who["id"])
    gate = bool(who.get("cf_jwt"))
    base = "/_box" if gate else ""
    st, more_data = portal_bundle(ip, who, tab)
    shared, msg, where, tg, team = (more_data[k] for k in ("shared", "msg", "where", "tg", "team"))
    logins = st.get("logins") or {}
    btn = portal_btn(tok, base)
    view = str((result or {}).get("_view") or "")
    if result and not card:
        ptab, card = place_of(result)
        tab = tab or ptab
    in_start = bool(result) and card == "start"

    # Whether they can reach the box over Tailscale isn't known here (friends invited by email have no Tailscale
    # id on record even once the owner shares the box), so everyone gets the setup prompt: its first step checks.
    on_tailnet = bool((rec or {}).get("ts_id")) or not gate or not CF  # known to reach the Tailscale IP (ssh line)

    start, state = start_card(name, st, btn, base, gate, welcome, result if in_start else None,
                              new=is_new(rec))

    out = []
    if who["display"] != name:  # the start card is the greeting; only say which account this is when it differs
        out.append(f"<p class='greet'>Hi {e(who['display'])}. Your account on {e(here_name())} is <b>{e(name)}</b>.</p>")
    if state == "S1":  # brand new: one thing to do. The tabs appear once their AI is logged in.
        out.append(start)
        if CF and gate:
            out.append(sign_out_line(who.get("login", "")))
        return dashboard_end("My dashboard", out, {}, gate)

    tab = resolve_tab(tab)
    res_html = "" if in_start or not result else result_html(result, btn, tok, base)
    slot = Slot(card, res_html)
    out.append(tab_bar(base, FRIEND_TABS, tab, {"messages": (len(unread(msg)), "")}))
    parts = []
    try:
        if tab == "home":
            parts += [start, hackathon_banner(name), needs_section(needs_items(base, msg, st, name, btn=btn), slot),
                      team_work_card(more_data.get("work"), display_names(where)),
                      people_section(where, name, tok, base, slot), activity_part(name),
                      "" if gate else glossary_section()]
        elif tab == "messages":
            parts.append(inbox_section(msg, where, tok, base, bool(tg.get("linked")), slot,
                                       compose_open=view == "msg" and not (result or {}).get("ok"), pre=pre))
        elif tab == "servers":
            parts.append(servers_section(st, shared, btn, base, slot=slot))
            # what finished agent sessions left running (lib/sbsweep.py), only when there is something
            parts.append(cleanup_section(st, btn, slot))
            # what's using memory right now, with Stop buttons (lib/sbrunning.py): right under the servers it includes
            parts.append(running_section(name, rec, st, btn, slot))
        elif tab == "machines":
            parts.append(machines_tab(False, {str(b) for b in (st.get("boxes") or {})}, where,
                                      st.get("t3_links") if isinstance(st.get("t3_links"), dict) else {}))
            parts.append(placements_card(more_data.get("work")))
        else:
            parts += account_tab(who, name, rec, st, logins, tg, team, where, tok, base, btn, slot, rng,
                                 on_tailnet, gate, more_open=card == "more" and bool(result),
                                 key_open=card == "more" and view == "add-key")
    except Exception as ex:  # noqa: BLE001
        print(f"portal {tab}: {ex!r}", file=sys.stderr, flush=True)
        parts.append("<p class='err'>Couldn't load this part of the page.</p>")
    out.append(tab_body(tab, parts, slot, res_html))
    return dashboard_end("My dashboard", out, st, gate, tab)


def account_tab(who, name, rec, st, logins, tg, team, where, tok, base, btn, slot, rng, on_tailnet, gate,
                more_open=False, key_open=False):
    """The friend's Account tab: one row per login and setting, teammates' agents, projects, usage, more options."""
    e = html.escape
    acct = []

    def row(k, d, a=""):
        acct.append((k, d, a))
    if "gh" in logins:
        gh_who = (st.get("accounts") or {}).get("gh") or ""
        row("GitHub", ('<span class="dot ok"></span>Connected' + (f" as {e(gh_who)}" if gh_who else "")
                       + ". Your agent saves your code there.") if logins["gh"]["ok"] else
            '<span class="dot"></span>Not connected. Your agent uses GitHub to save your code online.',
            "" if logins["gh"]["ok"] else btn("login", "Connect GitHub", "gh", primary=False, small=True))
    if "t3connect" in logins:
        row("T3 app", '<span class="dot ok"></span>Connected. Open the T3 app on your phone or laptop and sign in to '
            'T3 there.' if logins["t3connect"]["ok"] else
            '<span class="dot"></span>Not set up (optional). The T3 app lets you talk to your agent from your phone or '
            'laptop; Open T3 in the browser works without it.',
            (f"<a class='btn secondary sm' href='{base}/me?tab=home#app'>Show me how</a> " + t3_app_elsewhere(st, logins, btn))
            if logins["t3connect"]["ok"] else btn("login", "Set up the T3 app", "t3connect", primary=False, small=True))
    trow = telegram_row(tg, tok, base)
    if trow:
        row(*trow)
    if "issues_on" in st:
        row(*issues_row(st, btn))
    parts = [ai_accounts_section(st, logins, btn, tok, base, slot)]
    parts.append(connections_card(acct, slot))
    parts.append(skills_section(st, tok, base, btn, slot))
    parts.append(projects_section(st, tok, base, slot))
    parts.append(team_section(team, display_names(where), tok, base, slot))
    parts.append(archive_notice(name, tok, base, slot))
    parts.append(usage_card(name, rec, st, btn, rng, base, slot))

    # ---- more options ----
    more = []
    mail = (rec or {}).get("email") or ""
    if CF and gate:
        more.append(f"<h3>Your phone</h3><p>Open <b>{e(PUBLIC)}</b> on your phone and sign in with "
                    f"<b>{e(who.get('login', ''))}</b>.</p><p>Want the T3 app there? Tell your agent: "
                    "<b>Connect my phone</b>. It gives you the steps and a code.</p>")
    elif CF and PUBLIC:  # the tailnet page: the way off Tailscale is the public site
        more.append("<h3>Without Tailscale</h3><p>" + (
            f"Open <a href='{e(PUBLIC)}/'>{e(PUBLIC)}</a> and sign in with <b>{e(mail)}</b>." if mail else
            f"Ask the owner to link your email to this account. Then open <a href='{e(PUBLIC)}/'>{e(PUBLIC)}</a> "
            "and sign in with it.") + "</p>")
    term = ["<h3>Terminal access</h3>"]
    if CF and gate:
        term.append(connect_section(name))
    ssh_cmd = f"ssh {name}@{box_ip()}"
    term.append(f"""<details{' open' if key_open else ''}><summary class="sub" style="cursor:pointer">Add an SSH key yourself</summary>
{('<p>Your key is set up. Connect with:</p><pre>' + e(ssh_cmd) + '</pre>' if on_tailnet else
  '<p>Your key is set up.</p>') if st.get('ssh') else
 '<p class="mut">Paste your public key (<code>cat ~/.ssh/id_ed25519.pub</code> on your computer).</p>'}
<form method="post" action="{base}/me"><input type="hidden" name="token" value="{tok}">
<input type="hidden" name="action" value="add-key">
<textarea name="sshkey" required placeholder="ssh-ed25519 AAAA... you@laptop" aria-label="Your SSH public key"></textarea>
<button class="secondary">Add SSH key</button></form></details>""")
    more.append("".join(term))
    if "claude" in logins and not any(logins[k]["ok"] for k in AI_LOGINS if k in logins):
        more.append("<h3>Claude API key</h3><div>Using a Claude API key? "
                    + btn("login", "Sign in with the Anthropic Console", "claude", '<input type="hidden" name="console" value="1">',
                          link=True) + ".</div>")
    if CF and gate:
        more.append("<h3>This page</h3><p>" + ("<a href='/_box/direct-off'>Show this page first again</a>"
                                              if who.get("direct") else
                                              "<a href='/_box/direct-on'>Go straight to T3 next time</a>") + ".</p>")
    parts.append(f"<details class='sec more blk' id='more' data-card='more'{' open' if more_open else ''}>"
                 "<summary>More options<span class='sub'>your phone, and terminal access for technical users</span></summary>" + slot("more")
                 + "".join(more) + "</details>")
    if CF and gate:
        parts.append(sign_out_line(who.get("login", "")))
    return parts


LOGIN_DONE = {"t3connect": "?tab=home#app", "gh": "?tab=account#account"}  # where a finished login's page lands
# root's and `box _portal`'s short internal answers, said so a person knows what happened and what to do
PLAIN_ERRORS = {
    "unknown action": "That button didn't work, probably because this page is out of date. Refresh it and try again.",
    "bad request": "That button didn't work, probably because this page is out of date. Refresh it and try again.",
    "no such server": "That server isn't there any more. Refresh the page to see your servers now.",
    "unknown server": "That server isn't there any more. Refresh the page to see your servers now.",
    "unknown machine": "That machine isn't one of yours any more. Refresh the page to see your machines now.",
    "unknown login": "That sign-in isn't available here. Refresh the page and try again.",
    "no such project": "That project isn't there any more. Refresh the page.",
    "no answer in time": "This machine didn't answer in time. Try again in a minute.",
}


def plain_error(err):
    err = sb.printable(str(err or "")).strip() or "Something went wrong. Try again in a minute."
    return PLAIN_ERRORS.get(err.lower().rstrip("."), err[:1].upper() + err[1:])


def portal_result(res, btn, base=""):
    e = html.escape
    if not res.get("ok"):
        return notice(e(plain_error(res.get("error"))), "bad")
    view = str(res.get("_view") or "")
    if view.endswith("-logs"):
        return logs_card(res, btn, base)
    if view == "backup-password":
        return (f"<div class='card'><h3>Backup password of {e(here_name())}</h3><p>Save it in your password manager. It "
                "opens the backups on this machine's second drive when the machine itself is gone.</p>"
                f"<pre style='white-space:pre-wrap;user-select:all'>{e(str(res.get('secret') or ''))}</pre></div>")
    if view == "boost":  # older pages: boosts are gone, root explains why
        return notice(e(str(res.get("message") or "Memory limits are automatic now.")))
    if view == "power":  # turning on or off has only started: in progress, not a check mark
        msg = sb.printable(str(res.get("message") or "Done."))[:300]
        if res.get("_busy") and "wake signal" in msg:
            msg += " It usually takes a minute or two to start; its card shows Online when it's back."
        return notice(e(msg), "busy" if res.get("_busy") else "ok")
    if view == "projects":  # "Keep on all machines" only queues the first copy: in progress, not a check mark
        return notice(e(sb.printable(str(res.get("message") or "Done."))[:300]), "busy" if res.get("_busy") else "ok")
    if view in ("hackathon", "msg", "where", "telegram", "telegram-setup", "restore", "team", "ai-account",
                "serve-set", "running-any", "serve-describe", "shared-describe", "running-ok", "project-keep",
                "issues", "friend", "invite-revoke", "janitor", "janitor-item", "machine-cancel", "machine-remove"):
        return notice(e(sb.printable(str(res.get("message") or "Done."))[:300]))
    if view.endswith("-ctl") or view == "request-update":
        msg = res.get("message") or f"{res.get('key', '')}: done"
        busy = view == "request-update"  # the update has only started; a check mark would claim it's done
        return notice(e(sb.printable(msg)[:300]), "busy" if busy else "ok")
    if res.get("invite_message") is not None and res.get("ok"):
        link = safe_url(res.get("invite_link"), ("https://",))
        email = e(res.get("invite_email") or "")
        hint = f"Ask them to sign in with <b>{email}</b>." if email else "Send your friend this sign-in link."
        address = f'<p>{hint}</p><p><code><output id="invite-link">{e(link)}</output></code></p>' if link else ""
        copy = '<button type="button" class="sm" data-copy="invite-link">Copy link</button>' if link else ""
        return (f"<div class='card'><h3>Invite ready{(' for ' + e(res['invite_user'])) if res.get('invite_user') else ''}"
                f'</h3>{address}<div class="acts">{copy}'
                '<button type="button" class="sm secondary" data-copy="invite-message">Copy message</button></div>'
                f'<details class="byhand"{"" if link else " open"}><summary>Preview message</summary>'
                f'<p><output id="invite-message">{e(str(res["invite_message"]))}</output></p></details></div>')
    if res.get("pair_url"):
        return f"""<div class="card"><h3>Your T3 is ready</h3>
<p><a class="btn" href="{e(safe_url(res['pair_url']))}" target="_blank" rel="noopener">Open T3</a></p>
<p class="sub">This link works once, for 30 minutes. Next time just open <b>{e(res.get('url', ''))}</b>,
or come back here for a new link on another device.</p></div>"""
    if res.get("key_added"):
        return notice("SSH key added.")
    if res.get("done"):
        return notice("Signed in with Google. " + AGY_T3 if res.get("key") == "antigravity" else "Signed in.")
    if "_tok" not in res:  # not a login in progress: any other answer is a finished sentence from root
        return notice(e(sb.printable(str(res.get("message") or "Done."))[:300]))
    key, url = res.get("key", ""), safe_url(res.get("url"), ("https://",))
    open_btn = f'<a class="btn" style="margin-top:0" href="{e(url)}" target="_blank" rel="noopener">Open the sign-in page</a>'
    if res.get("paste"):
        return f"""<div class="card"><h3>Finish signing in</h3>
<p>1. {open_btn}</p><p>2. Sign in. The page then shows a code. Copy it and paste it here:</p>
<form method="post" action="{base}/me"><input type="hidden" name="token" value="{e(res['_tok'])}">
<input type="hidden" name="action" value="code"><input type="hidden" name="key" value="{e(key)}">
<input name="code" autocomplete="off" required placeholder="paste the code" aria-label="The code from the sign-in page"><button>Finish</button></form></div>"""
    if key == "t3connect":
        head = ("<h3>Set up the T3 app</h3><p>Sign in to your T3 account once. After that, the T3 app on your phone and laptop "
                f"finds {e(here_name())} by itself, from anywhere. Your T3 restarts once, so an agent that's working right "
                "now gets interrupted.</p>")
        open_btn = open_btn.replace("Open the sign-in page", "Open the T3 sign-in page")
    else:
        head = "<h3>Finish signing in</h3>"
    return f"""<div class="card">{head}
<p>1. {open_btn}</p><p>2. Sign in and type this code:</p>
<p class="big" style="letter-spacing:.08em">{e(res.get('code') or '')}</p>
<p id="wait" class="mut">3. That's it. This page moves on by itself once you're in.</p>
<div class="sub">Not moving? {btn("check", "Check now", key, primary=False, small=True)}</div></div>
<script>
(function(){{const body=new URLSearchParams({{token:{json.dumps(res['_tok'])},action:"check",
key:{json.dumps(key)},format:"json"}});const t0=Date.now();
async function poll(){{if(Date.now()-t0>15*60*1000){{document.getElementById("wait").textContent=
"The code expired. Reload this page and start again.";return}}
try{{const r=await fetch("{base}/me",{{method:"POST",body}});const j=await r.json();
if(j.done){{location.href="{base}/me{LOGIN_DONE.get(key, '')}";return}}}}catch(e){{}}setTimeout(poll,3000)}}
setTimeout(poll,4000)}})();</script>"""


def landing(email=None):
    e = html.escape
    owner = email and email in sb.owner_emails(CFG)
    return page(here_name(), f"""<div class="box"><h1>{e(here_name())}</h1>
<p>This is a private {e(BRAND)} machine: a computer friends share, where AI agents build things for them.</p>
<p>You're signed in as <b>{e(email or '?')}</b>{"" if owner else ", but there's no account for that email here"}.</p>
{"<p>You're the owner, but this machine couldn't find your own account on it. Ask your agent on the machine "
 "to check which account the owner login should open.</p>" if owner else
 f"<p>To get in, ask the person who runs this machine to invite <b>{e(email or 'your email')}</b>. They get a "
 "message to send you with a link; open it while signed in with this email and you're in.</p>"}
<p class="mut">Wrong email? Sign out, then sign in with the email your friend invited.</p>
<p><a class="btn secondary" href="/cdn-cgi/access/logout">Sign in with a different email</a></p></div>""", gate=True, member=False)


def invite_form_token(tok, email):
    # A second submit may arrive after the invite record is gone, even from a different sign-in.
    return token_for("gate", f"invite:{sb.token_hash(tok)}:{email}")


def invite_page(tok, err=None, form=None, email=None):
    e = html.escape
    form = form or {}
    inv = sb.gate_lookup("invites", tok)[0]
    if not inv:
        return page("Invite", """<div class="box"><h1>This invite link doesn't work</h1>
<p>It was already used or it has expired. Ask your friend for a new one.</p></div>""", gate=True, member=False)
    if not email or str(inv.get("email") or "").lower() != email:
        return page("Invite", f"""<div class="box"><h1>This invite is for a different email</h1>
<p>You're signed in as <b>{e(email or '?')}</b>, but this invite was made for another address.
Sign out and sign in with the email your friend invited, or ask the friend who invited you for an invite for
this one.</p><p><a class="btn secondary" href="/cdn-cgi/access/logout">Sign in with a different email</a></p></div>""",
                gate=True, member=False)
    ftok = invite_form_token(tok, email)
    return page("Join", f"""<div class="box"><h1>Join {e(BRAND)} on {e(here_name())}</h1>
<p>Signed in as <b>{e(email)}</b>. This is the email you'll use to come back.</p>
<p>We'll choose a free username for you. Your dashboard opens next.</p>
{f'<p role="alert" class="err">{e(plain_error(err))}</p>' if err else ''}
<form method="post" action="/i/{e(tok)}"><input type="hidden" name="token" value="{ftok}">
<details class="byhand" open>
<summary>Choose a username instead</summary>
<label for="jn-user">Username (optional)</label>
<input id="jn-user" name="username" value="{e(form.get('username', ''))}" pattern="[a-z][a-z0-9]{{2,15}}"
 aria-describedby="jn-rule" maxlength="16"
 autocomplete="off" autocapitalize="none" spellcheck="false">
<p class="sub" id="jn-rule">Use 3–16 lowercase letters or digits, starting with a letter.</p></details>
<button type="submit">Create my account</button></form>
<h2>What you get</h2><ul>
<li>Your own T3 workspace. Sign in to your own AI account to start working with an agent.</li>
<li>{e(limits_text())}</li>
<li>{e(archive_text())}</li>
</ul></div>""", gate=True, member=False)
