"""People on the website (lib/sharedbox-web), the dashboard's side of `box msg`, `box where` and `box telegram`:
messages, who's here, phone alerts, and friends' agents in your T3."""

import html
import json
import time

import sbcommon as sb
from sbwebcore import USER_RE
from sbwebhtml import NO_SLOT, ago_text, ask, card_head, display_names, hidden, portal_btn, safe_url

LEVEL_PILL = {"critical": ("bad", "Urgent"), "high": ("warn", "High"), "low": ("", "Low")}


def inbox_section(msg, where, tok, base, tg_linked=False, slot=None, compose_open=False, pre=None):
    """Messages for this person, most urgent first, with Done / Reply / Clear, and a "Message someone" form.
    compose_open: the form stays open after a send that failed."""
    e = html.escape
    head = "<div class='blk' id='messages' data-card='messages'><div class='dash-h'><h2>Messages"
    if not msg.get("ok"):
        return (head + "</h2></div><section class='sec'>" + (slot or NO_SLOT)("messages")
                + "<p class='mut' style='margin:0'>Couldn't load your messages just now. Refresh in a minute.</p>"
                "</section></div>")
    names = display_names(where)
    nm = (lambda u: names.get(u) or u)
    msgs = [m for m in msg.get("messages") or [] if isinstance(m, dict) and m.get("id")]
    unread = sum(1 for m in msgs if not m.get("read"))
    out = [head + (f" <span class='pill warn'>{unread} new</span>" if unread else "") + "</h2></div>",
           "<section class='sec'>", (slot or NO_SLOT)("messages")]
    if not msgs:
        out.append("<p class='mut' style='margin:0'>Nothing waiting for you. When a teammate (or their agent) sends you "
                   "something, it shows up here" + (" and on your phone." if tg_linked else ".") + "</p>")
    else:
        items = []
        for m in msgs[:10]:
            lv = LEVEL_PILL.get(m.get("level"))
            pills = (f" <span class='pill {lv[0]}'>{lv[1]}</span>" if lv else "") + (
                f" <span class='pill'>{e(str(m['status']))}</span>" if m.get("status") else "")
            meta = [f"from {e(nm(m.get('from')))}", e(ago_text(m.get("ts")))]
            if m.get("due_text"):
                meta.append("due " + e(m["due_text"]))
            if (m.get("count") or 1) > 1:
                meta.append(f"sent {int(m['count'])} times")
            ctx = f"<p class='ctx'>{e(m['context'])}</p>" if m.get("context") else ""
            items.append(
                f"<div class='item{'' if m.get('read') else ' unread'}'><div class='mh'><b>{e(m.get('title') or '')}</b>"
                f"{pills}</div><div class='sub'>{' · '.join(meta)}</div>{ctx}<div class='acts'>"
                f"<form method='post' action='{base}/me' style='display:inline'>{hidden(tok, action='msg', op='done', id=m['id'])}"
                f"<button class='sm'>Done (tells {e(nm(m.get('from')))})</button></form>"
                f"<details class='rp'><summary class='btn secondary sm'>Reply</summary>"
                f"<form method='post' action='{base}/me'>{hidden(tok, action='msg', op='reply', id=m['id'])}"
                f"<textarea name='text' required maxlength='4000' aria-label='Your reply' placeholder='Your reply to "
                f"{e(nm(m.get('from')))}'></textarea><button class='sm'>Send</button></form></details>"
                f"<form method='post' action='{base}/me' style='display:inline'>{hidden(tok, action='msg', op='archive', id=m['id'])}"
                f"<button class='linkbtn' aria-label='Hide: {e(m.get('title') or 'message')}'>Hide</button></form></div></div>")
        out.append("<div class='srv msgs'>" + "".join(items) + "</div>")
        if len(msgs) > 10:
            out.append(f"<p class='sub'>And {len(msgs) - 10} more. Ask your agent: \"go through my messages\".</p>")
    people = [u for u in msg.get("people") or [] if u != msg.get("you")]
    sent = [m for m in msg.get("sent") or [] if isinstance(m, dict)]
    pre = pre or {}
    if people:
        opts = "".join(f"<option value='{e(u)}'{' selected' if u == pre.get('to') else ''}>{e(nm(u))}</option>"
                       for u in people)
        compose_open = compose_open or pre.get("to") in people
        out.append(
            f"<details class='compose' id='compose'{' open' if compose_open else ''}>"
            "<summary class='btn secondary sm'>Write a message</summary>"
            f"<form method='post' action='{base}/me'>{hidden(tok, action='msg', op='send')}"
            f"<label for='ms-to'>To</label><select id='ms-to' name='to' required>{opts}</select>"
            f"<label for='ms-title'>What's it about</label><input id='ms-title' name='title' required maxlength='60' value='{e(pre.get('title') or '')}' "
            "placeholder='Fix the login page'>"
            "<label for='ms-ctx'>Details <span class='sub'>(what's going on, what you need)</span></label>"
            "<textarea id='ms-ctx' name='context' required maxlength='4000' placeholder='Their AI agent may read this too, so say "
            "what done looks like.'></textarea>"
            "<div class='two'><div><label for='ms-level'>How urgent</label><select id='ms-level' name='level'><option value='low'>Low</option>"
            "<option value='normal' selected>Normal</option><option value='high'>High</option>"
            "<option value='critical'>Urgent (phones buzz)</option></select></div><div><label for='ms-due'>Due <span class='sub'>(optional)</span></label><input id='ms-due' name='due' "
            "maxlength='40' placeholder='tomorrow 6pm'></div></div>"
            "<button>Send</button></form></details>")
    if sent:
        def answer(m):
            if m.get("answer"):
                return e(str(m["answer"]))
            return (f"read by {e(nm(m.get('to')))} {e(ago_text(m['seen']))}" if m.get("seen") else
                    f"{e(nm(m.get('to')))} hasn't read it yet")
        out.append("<h3 style='margin:20px 0 6px'>You sent</h3><ul class='ev'>" + "".join(
            f"<li><b>{e(m.get('title') or '')}</b> <span class='sub'>to {e(nm(m.get('to')))} · {answer(m)}</span></li>"
            for m in sent) + "</ul>")
    out.append("</section></div>")
    return "".join(out)


def people_section(where, me, tok, base, slot=None):
    """Who's here: everyone's status in their own words and a rough "active" hint, and a form for your own."""
    e = html.escape
    if not where.get("ok"):
        return ""
    ppl = [p for p in where.get("people") or [] if isinstance(p, dict) and p.get("user")]
    mine = next((p for p in ppl if p["user"] == me), {"user": me, "name": me})
    rows = []
    for p in sorted(ppl, key=lambda p: (p["user"] != me, not p.get("active_now"), str(p.get("name")).lower())):
        act = str(p.get("activity") or "")
        dot = "ok" if p.get("active_now") else ""
        status = (e(p["status"]) + (f" <span class='sub'>until {e(p['until_text'])}</span>" if p.get("until_text") else "")
                  if p.get("status") else "<span class='mut'>No status</span>")
        rows.append(f"<li><span class='who'><b>{e(p.get('name') or p['user'])}</b>"
                    + (" <span class='sub'>(you)</span>" if p["user"] == me else "")
                    + f"</span><span class='st'>{status}</span><span class='ac'><span class='dot {dot}'></span>"
                    f"{e(act if act != 'private' else 'hidden')}</span></li>")
    form = (f"<form method='post' action='{base}/me' class='status'>{hidden(tok, action='where', op='set')}"
            "<div class='fld'><label for='st-what'>What are you up to?</label><input id='st-what' name='status' required "
            "maxlength='80' placeholder='For example: in class, asleep, at the hackathon'></div>"
            "<div class='fld'><label for='st-until'>Until <span class='sub'>(optional)</span></label><input id='st-until' "
            "name='until' maxlength='40' placeholder='3pm, tomorrow 9am'></div>"
            "<button class='sm'>Show my status</button></form>")
    clear = (f"<form method='post' action='{base}/me' style='display:inline'>{hidden(tok, action='where', op='set', clear='1')}"
             "<button class='linkbtn'>Clear my status</button></form>") if mine.get("status") else ""
    private = mine.get("activity") == "private"
    failed = slot and slot.card == "people" and "note bad" in slot.body  # a refused status: the form stays open
    priv = (f"<form method='post' action='{base}/me' style='display:inline'>"
            f"{hidden(tok, action='where', op='private', private='' if private else '1')}"
            f"<button class='linkbtn'>{'Turn on' if private else 'Turn off'}</button></form>")
    privacy = ("<b>Show when I was last active</b>: off. Others don't see when you last used this machine. "
               if private else
               f"<b>Show when I was last active</b>: on. Others see when you last used this machine "
               f"(<b>{e(mine.get('activity') or 'new here')}</b>), never what you're doing. ") + priv
    return ("<div class='blk' id='people' data-card='people'><div class='dash-h'><h2>Who's here</h2></div>"
            + "<section class='sec'>" + (slot or NO_SLOT)("people") + "<ul class='pres'>" + "".join(rows) + "</ul>"
            + f"<details class='mystatus'{' open' if failed else ''}><summary class='btn sm secondary'>Your status</summary>{form}"
              "<div class='sub' style='margin:8px 0 0'>Everyone with an account on this machine sees it. Your agent can "
              f"set it too (\"tell people I'm in class till 3\"). {clear}</div><div class='sub' style='margin:4px 0 0'>"
              f"{privacy}</div></details>"
            + "</section></div>")


def telegram_row(tg, tok, base, owner=False):
    """(label, description, actions) for the "Phone alerts" account row."""
    e = html.escape

    def form(op, label, primary=False, danger=False, extra=None, conf=""):
        cls = "sm" + ("" if primary else " danger" if danger else " secondary")
        return (f"<form method='post' action='{base}/me' style='display:inline'{conf}>"
                f"{hidden(tok, action='telegram', op=op, **(extra or {}))}<button class='{cls}'>{e(label)}</button></form>")
    if not tg.get("ok"):
        return None
    if not tg.get("ready"):
        if owner:
            return ("Phone alerts", "<span class='dot'></span>Telegram isn't turned on for this machine yet.",
                    f"<a class='btn secondary sm' href='{base}/me?tab=settings#telegram-setup'>Set up Telegram</a>")
        return ("Phone alerts", "<span class='dot'></span>Not available on this machine yet: the owner hasn't set up "
                "its Telegram bot.", "")
    if tg.get("linked"):
        quiet = tg.get("notify", "important") == "important"
        return ("Phone alerts",
                f"<span class='dot ok'></span>Telegram, as {e(tg.get('handle') or 'you')}. "
                + ("You get urgent messages and ones due within a day." if quiet else "You get every message.")
                + (" Your agent is locked there after too many wrong PINs. Ask an agent in T3 to reset the PIN."
                   if tg.get("blocked") else " You can also write to your agent there."),
                form("test", "Send a test alert") + " "
                + form("notify", "Send me every message" if quiet else "Send me only urgent ones",
                       extra={"level": "all" if quiet else "important"})
                + " " + ask(portal_btn(tok, base), "telegram", "Disconnect Telegram",
                            "Your phone stops getting alerts, and you can't write to your agent from there. Your "
                            "messages still show on this page, and you can connect again any time.", "", "<input type='hidden' name='op' value='unlink'>",
                            go="Disconnect"))
    return ("Phone alerts", "<span class='dot'></span>Off for you. The machine's Telegram bot is ready: connect your "
            "phone to get your messages and write to your agent there.",
            form("link", "Connect Telegram", primary=True))


def telegram_link_card(res, tok, base):
    """After "Connect Telegram": one big button (a one-time t.me link), a QR code for a laptop, and a poll."""
    e = html.escape
    url = safe_url(res.get("url"), ("https://t.me/",))
    try:
        import sbqr
        qr = sbqr.svg(url, scale=5)
    except Exception:  # noqa: BLE001 - the button alone still works
        qr = ""
    return f"""<div class="card tg" id="telegram"><h3>Connect Telegram</h3>
<div class="tgrow"><div><p>1. <a class="btn" style="margin-top:0" href="{e(url)}" target="_blank" rel="noopener">Open Telegram</a></p>
<p>2. Tap <b>Start</b> at the bottom of the chat. That's it.</p>
<p id="tgwait" class="sub">This page notices by itself once you're connected. The link works once, for 15 minutes.</p></div>
{f'<div class="qr"><div class="qrbox">{qr}</div><p class="sub">On your laptop? Scan this with your phone.</p></div>' if qr else ''}</div>
<p class="sub">No Telegram? <a href="https://telegram.org/apps" target="_blank" rel="noopener">Get it here</a>, then come back.
Your messages always show on this page too.</p></div>
<script>(function(){{const body=new URLSearchParams({{token:{json.dumps(tok)},action:"telegram",op:"status",format:"json"}});
const t0=Date.now();async function poll(){{if(Date.now()-t0>15*60*1000){{document.getElementById("tgwait").textContent=
"The link expired. Press Connect Telegram again.";return}}try{{const r=await fetch("{base}/me",{{method:"POST",body}});
const j=await r.json();if(j.linked){{location.href="{base}/me?tab=account#account";return}}}}catch(e){{}}setTimeout(poll,3000)}}
setTimeout(poll,3000)}})();</script>"""


def telegram_setup_section(tg, tok, base, slot=None):
    """Owner settings: give the machine a Telegram bot (one token from @BotFather), or see that it's on."""
    e = html.escape
    if tg.get("ready"):
        body = (f"<p style='margin-top:0'><span class='dot ok'></span><b>On</b> as "
                f"<a href='https://t.me/{e(tg.get('bot') or '')}' target='_blank' rel='noopener'>@{e(tg.get('bot') or '')}</a>. "
                "Each person connects their own phone from their Account tab (Phone alerts).</p>"
                "<div class='acts'>" + ask(portal_btn(tok, base), "telegram-setup", "Turn off Telegram",
                      "Nobody on this machine gets phone alerts until it's on again. Everyone's phone connections "
                      "are kept and work again when you turn it back on.", "",
                      "<input type='hidden' name='op' value='off'>", go="Turn it off for everyone")
                + "<details class='sdet'><summary class='btn sm secondary'>Use a different bot</summary><div class='sdb'>"
                "<div class='sub'>Paste its token (<a href='https://core.telegram.org/bots/tutorial#obtain-your-bot-token' "
                "target='_blank' rel='noopener'>how to get one</a>).</div>")
    else:
        body = ("<p style='margin-top:0'><span class='dot'></span><b>Off</b>. With it on, people get their messages on "
                "their phone, and can set their status or ask where someone is by texting the bot.</p><ol class='steps'>"
                "<li>In Telegram, open <a href='https://t.me/BotFather' target='_blank' rel='noopener'>BotFather</a> "
                "(Telegram's tool for making bots) and send it <code>/newbot</code>. Give it a name, like “Our treehouse”.</li>"
                "<li>It answers with a long code called a token (it looks like <code>123456789:AAH…</code>). "
                "Paste it here. Or ask your agent to do this: <code>box telegram setup</code>.</li></ol>"
                "<p class='sub'>Step by step with pictures: <a href='https://core.telegram.org/bots/tutorial#obtain-your-bot-token' "
                "target='_blank' rel='noopener'>Telegram's guide to getting a bot token</a>.</p>")
    return ("<div class='blk' id='telegram-setup' data-card='telegram-setup'><h2>Telegram bot <span class='sub' "
            "style='font-weight:400'>for everyone on this machine</span></h2><section class='sec'>"
            + (slot or NO_SLOT)("telegram-setup") + body
            + f"<form method='post' action='{base}/me' class='inv'>{hidden(tok, action='telegram-setup')}"
            "<input type='password' name='tgtoken' required autocomplete='off' placeholder='token from BotFather' "
            "aria-label='Bot token from BotFather'><button class='sm'>"
            + ("Switch to this bot" if tg.get("ready") else "Turn on Telegram") + "</button></form>"
            + ("</div></details></div>" if tg.get("ready") else "") + "</section></div>")


def day(text):
    """A YYYY-MM-DD date the way the rest of the site writes it (Nov 19)."""
    try:
        return time.strftime("%b %-d", time.strptime(str(text)[:10], "%Y-%m-%d"))
    except ValueError:
        return str(text)


def team_section(team, names, tok, base, slot=None):
    """Teammates' agents in your T3: who can, a Stop button each, and a form to let someone in."""
    e = html.escape
    if not team.get("ok") or not team.get("people"):
        return ""
    nm = (lambda u: names.get(u) or u)
    access = team.get("access") or {}
    grants = [g for g in team.get("grants") or [] if isinstance(g, dict) and g.get("to")]
    out = [card_head("team", "Friends' agents in your T3"),
           (slot or NO_SLOT)("team")]
    out.append("<p class='sub' style='margin-top:0'>Let a friend's AI agents work in your T3: open "
               "your projects, read code, run things. Handy at a hackathon when their agent needs to fix something "
               "in your app. You can remove their access any time.</p>")
    if grants:
        out.append("<ul class='rows'>" + "".join(
            f"<li><span class='k'>{e(nm(g['to']))}</span><span class='d'>has access" + (f" since {e(day(g['since']))}" if g.get("since") else "")
            + (f" · last used {e(g['last'])}" if g.get("last") else "") + "</span><span class='a'>"
            f"<form method='post' action='{base}/me' style='display:inline'>{hidden(tok, action='team', op='revoke', to=g['to'])}"
            "<button class='sm danger'>Remove access</button></form></span></li>" for g in grants) + "</ul>")
    opts = "".join(f"<option value='{e(u)}'>{e(nm(u))}</option>" for u in team["people"])
    lv = "".join(f"<option value='{e(k)}'{' selected' if k == 'approval-required' else ''}>{e(v)}</option>"
                 for k, v in access.items())
    means = {"read-only": "their agents can open your projects and read code, but change nothing",
             "approval-required": "their agents ask you in T3 before they edit a file or run a command",
             "full-access": "their agents edit files and run commands in your T3 without asking"}
    until = time.strftime("%b %-d", time.localtime(time.time() + 30 * 86400))
    out.append(f"<form method='post' action='{base}/me' class='team'>{hidden(tok, action='team', op='grant')}"
               f"<div class='two'><div><label for='tm-to'>Friend</label><select id='tm-to' name='to'>{opts}</select></div>"
               f"<div><label for='tm-acc'>What their agents may do</label><select id='tm-acc' name='access'>{lv}</select>"
               "</div></div><ul class='hkl sub' style='margin:8px 0 0'>" + "".join(
                   f"<li><b>{e(access[k])}</b>: {e(v)}.</li>" for k, v in means.items() if k in access)
               + f"</ul><button class='sm'>Give access</button></form>"
               f"<p class='sub' style='margin:8px 0 0'>Access given today ends around {e(until)}. If it stops working, "
               "press Give access again.</p></section></div>")
    return "".join(out)


def compose_pre(q):
    """?to=NAME&title=TEXT on /me: the Messages tab opens a new message to NAME about TEXT (owner_link)."""
    to = (q.get("to") or [""])[0]
    return {"to": to if USER_RE.fullmatch(to) else "",
            "title": sb.printable((q.get("title") or [""])[0])[:60]}
