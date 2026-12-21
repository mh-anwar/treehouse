"""Getting the T3 app on a phone or laptop connected (lib/sharedbox-web): setup prompts and how-to cards."""

import html
import time

import sbcommon as sb
import sbconnect
from sbwebcore import CFG, dashboard_url, here_name, many_machines
from sbwebhtml import CHECK

PROMPT_FAIL = "Couldn't make your prompt. Try again in a minute. If it still fails, tell the owner."


def ts_facts(rec):
    """What this machine's Tailscale says about the friend's account (login, sharee/member/...): for the setup prompt."""
    return sbconnect.ts_facts(sb.tailscale_status(), rec) if rec else {"login": "", "mode": ""}


def app_prompt_result(res, rec=None):
    """root's answer to `t3app` -> what the start card shows: the setup prompt, or the one failure line.
    `rec` (the friend's record) adds what the machine knows about their Tailscale account; root's answer lists the T3
    apps already connected."""
    pair = res.get("pair_url") if res.get("ok") else ""
    ts = ts_facts(rec) if pair else {}
    apps = [a for a in res.get("apps") or () if isinstance(a, dict)]
    prompt = sbconnect.app_prompt(pair, dashboard_url(), here_name(), ts_login=ts.get("login", ""),
                                  ts_mode=ts.get("mode", ""), apps=apps,
                                  expires=sbconnect.pair_expires(time.time())) if pair else ""
    if not prompt:
        return {"ok": False, "error": PROMPT_FAIL, "_view": "t3prompt"}
    return {"ok": True, "app_prompt": prompt, "app_pair_url": pair, "app_link": sbconnect.t3_app_link(pair),
            "_view": "t3prompt"}


def fleet_prompt_result(res):
    """root's answer to `t3app-all` -> the start card's all-machines setup prompt (one link per machine, and why a
    machine has none), or the one failure line."""
    machines = [m for m in (res.get("machines") or ()) if isinstance(m, dict) and m.get("box")] if res.get("ok") else []
    prompt = sbconnect.fleet_prompt(machines, dashboard_url(), ts_login=str(res.get("ts_login") or ""),
                                    expires=str(res.get("expires") or "")) if machines else ""
    if not prompt:
        return {"ok": False, "error": PROMPT_FAIL, "_view": "t3prompt"}
    return {"ok": True, "app_prompt": prompt, "fleet": machines, "_view": "t3prompt"}


def prompt_body(res, btn=None):
    e = html.escape
    if res.get("fleet"):
        return fleet_prompt_body(res, btn)
    other = ("<div class='sub'>Want the T3 app connected to all your machines at once? "
             + btn("t3prompt", "Get the prompt for all your machines", link=True, attrs=" data-busy='1'") + "</div>"
             if btn and many_machines() else "")
    return f"""<h3>Your setup prompt</h3>
<p class="sub">This is for the AI agent on your laptop, not for you to follow. Copy it, paste it into that agent, and
answer its questions.</p>
<textarea id="app-prompt" readonly rows="7" class="prompt">{e(res['app_prompt'])}</textarea>
<div class="line"><button type="button" data-copy="app-prompt">Copy prompt</button></div>
<p>Paste it into Claude Code, Codex or any agent on your laptop. It contains a one-time key to your T3, so it works
once and only for the next 30 minutes. If that time passes, come back here and press the button again for a fresh
one.</p>
<details class="byhand"><summary>Do it by hand</summary>
<p class="sub">Install the app from <a href="https://t3.codes" target="_blank" rel="noopener">t3.codes</a>,
then <a href="{e(res['app_link'])}">open this link in the T3 app</a>.</p>
<p class="sub">If that doesn't open it: in the app, go to Settings, Environments, Add environment, pick Remote link,
and paste this into Host:</p>
<div class="copyrow"><input id="app-pair" readonly class="mono" value="{e(res['app_pair_url'])}" onclick="this.select()"
aria-label="Pairing link"><button type="button" class="sm secondary" data-copy="app-pair">Copy</button></div>
</details>{other}"""


def fleet_prompt_body(res, btn=None):
    """The all-machines setup prompt: which machines gave a link (and why one didn't), the prompt, and the
    single-machine prompt as the other choice."""
    e = html.escape
    rows = []
    for m in res["fleet"]:
        if m.get("pair_url"):
            rows.append(f"<li>{CHECK}<b>{e(m['box'])}</b>: ready. "
                        f"<a href=\"{e(sbconnect.t3_app_link(m['pair_url']))}\">Open in the T3 app</a></li>")
        else:
            rows.append(f"<li class='no'><b>{e(m['box'])}</b>: no link ({e(str(m.get('error') or 'no answer'))})</li>")
    one = (f"<div class='sub'>Only want {e(here_name())}? "
           + btn("t3prompt", f"Get the prompt for {here_name()} only", "here", link=True, attrs=" data-busy='1'")
           + "</div>" if btn else "")
    return f"""<h3>Your setup prompt for all your machines</h3>
<p class="sub">This is for the AI agent on your laptop, not for you to follow. Copy it, paste it into that agent, and
answer its questions. It connects the T3 app to each of these machines and tells you which ones worked:</p>
<ul class="machines">{''.join(rows)}</ul>
<textarea id="app-prompt" readonly rows="7" class="prompt">{e(res['app_prompt'])}</textarea>
<div class="line"><button type="button" data-copy="app-prompt">Copy prompt</button></div>
<p>Paste it into Claude Code, Codex or any agent on your laptop. It contains one-time keys to your T3 on each machine,
so it works once and only for the next 30 minutes. If that time passes, come back here and press the button again
for a fresh one.</p>{one}"""


T3_DOWNLOAD = "https://t3.codes/download"
T3_IOS = "https://apps.apple.com/us/app/t3-code-remote-claude-more/id6787819824"
T3_ANDROID = "https://play.google.com/store/apps/details?id=com.t3tools.t3code"


def app_help(more=""):
    """Under "Open T3 app" once T3 Connect is on: the app finds the machine through the T3 account, no VPN.
    more: a "set it up on your other machines too" button when some aren't yet."""
    e = html.escape
    return (f"<div class='appbox'><p><b>Laptop:</b> open the T3 app and sign in with your T3 account. <b>{e(here_name())}</b> "
            f"shows up by itself. No app yet? <a href='{T3_DOWNLOAD}' target='_blank' rel='noopener'>Download T3</a>.</p>"
            f"<p><b>Phone:</b> get the T3 app (T3 Code in the stores) for <a href='{T3_IOS}' target='_blank' rel='noopener'>iPhone</a> or "
            f"<a href='{T3_ANDROID}' target='_blank' rel='noopener'>Android</a> and sign in the same way.</p>"
            "<p class='sub'>Use the same T3 account you signed in with here. Any number of phones and laptops work. "
            "T3's free plan links up to 3 machines per person.</p>"
            + (f"<p>The T3 app isn't set up on your other machines yet. {more}</p>" if more else "") + "</div>")


OWNER_APP_LINK = ("Your T3 isn't linked to a T3 account yet, so the T3 app can't find this machine by itself. Ask "
                  "your agent here to link your T3 to your T3 account (box login t3connect) and restart it. After that, "
                  "this shows how to sign in on your phone and laptop.")


def owner_app_details(st):
    """The owner's "Open T3 app", next to "Open T3 in this browser": how to sign in once their own T3 Code is
    linked to T3 Connect (`box _portal status` reads the same data folder), else what to ask their agent. The
    owner's T3 is their own server, not the friends' sb-t3 unit, so there is no dashboard sign-in for it."""
    if not CFG.get("OWNER_T3_PORT", "").strip().isdigit():
        return ""
    t3c = (st.get("logins") or {}).get("t3connect")
    if not t3c:
        return ""
    body = app_help() if t3c.get("ok") else f"<div class='appbox'><p>{html.escape(OWNER_APP_LINK)}</p></div>"
    return f"<details class='appd' id='app'><summary class='btn secondary'>Use the T3 app</summary>{body}</details>"


def owner_app_row(st, logins, btn, base):
    """(label, description, action) for the owner's Account tab, or None when T3 isn't on this machine."""
    t3c = (st.get("logins") or {}).get("t3connect")
    if not t3c or not CFG.get("OWNER_T3_PORT", "").strip().isdigit():
        return None
    how = f"<a class='btn secondary sm' href='{base}/me?tab=home#app'>Show me how</a>"
    if t3c.get("ok"):
        return ("T3 app", '<span class="dot ok"></span>Connected. Open the T3 app on your phone or laptop and sign in '
                'to T3 there.', how + " " + t3_app_elsewhere(st, logins, btn))
    return ("T3 app", '<span class="dot"></span>Not set up. The T3 app lets you use T3 from your phone or laptop.', how)


def t3_app_elsewhere(st, logins, btn):
    """"Set it up on your other machines" for the T3 app, when it's connected here but not there yet."""
    if not (logins.get("t3connect") or {}).get("ok"):
        return ""
    need = [b for b, v in (st.get("boxes") or {}).items() if isinstance(v, dict) and v.get("ssh")
            and (v.get("logins") or {}).get("t3connect") is not True]
    if not need:
        return ""
    return btn("peer-login", "Set up the T3 app on " + (need[0] if len(need) == 1 else "your other machines"),
               "t3connect", primary=False, small=True)
