"""The website's building blocks (lib/sharedbox-web): the page frame, buttons, notices, result slots, and numbers and
times as people read them."""

import html
import time
import urllib.parse

import sbcommon as sb
import sbwebcore as core
from sbwebassets import CSS, FAVICON
from sbwebcore import BRAND, CFG, here_name


def page(title, body, gate=False, member=True, heading=""):
    """The whole page. heading: the page's name for screen readers, on pages whose own headings start lower (the
    dashboard's tabs). The header has no link to the page it's on: on the dashboard, Home is the first tab."""
    # "treehouse · treebox": the product first, this machine second (the same name the Machines tab uses)
    dash = title.endswith("dashboard")
    name = here_name()
    mark = f'<img src="{FAVICON}" width="18" height="18" alt="" class="logo">{html.escape(BRAND)} <span class="host">· {html.escape(name)}</span>'
    cur = ' aria-current="page"'
    links = (() if dash else (("/_box/me", "Home"),)) + (("/_box/features", "How it works"), ("/_box/app", "Open T3"))
    nav = (f'<a href="/_box/me" class="brand">{mark}</a>' + (
           '<nav aria-label="Site">' + "".join(
               f'<a href="{h}"{cur if t == title else ""}>{t}</a>' for h, t in links) + '</nav>'
           if member else "")
           if gate else f'<a href="/" class="brand">{mark}</a>'
           + (f'<nav aria-label="Site"><a href="{html.escape(core.PUBLIC)}/_box/me">Your dashboard</a></nav>'
              if title == "Usage" and core.PUBLIC else ""))
    full = f"{title} · {BRAND} · {name}" if title and title not in (core.HOST, name) else f"{BRAND} · {name}"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="{FAVICON}">
<title>{html.escape(full)}</title><style>{CSS}</style></head>
<body><a class="skip" href="#main">Skip to the page</a><header>{nav}</header>
<main id="main"><!--email_off-->{f'<h1 class="vh">{html.escape(heading)}</h1>' if heading else ""}{body}<!--/email_off--></main></body></html>"""


def limits_text():
    """What everyone gets, from the config (never hard-coded)."""
    lim = sb.user_limits(CFG)
    return (f"{lim.get('MEMORY_LOW') or 'an equal share of'} of memory guaranteed each, up to "
            f"{size(sb.parse_size(lim['MEMORY_MAX']))} when the machine has room, an equal share of the CPU, "
            f"and {CFG['DISK_BUDGET_GB']}G of disk.")


def archive_text():
    return (f"Your projects live in your home folder. One you haven't touched for {CFG['PROJECT_TTL_DAYS']} days is "
            f"archived only if it's fully pushed to git (restorable for {CFG['ARCHIVE_DAYS']} days). "
            "Nothing here is backed up, so use git.")


def size(n):
    """"9.6 GB" with a no-break space: a number and its unit never split across lines."""
    return sb.size_text(n).replace(" ", "\u00a0")


def safe_url(u, schemes=("https://", "http://")):
    u = str(u or "")
    return u if u.startswith(schemes) and len(u) < 4096 else ""


def ago_text(ts):
    try:
        d = max(0, time.time() - float(ts))
    except (TypeError, ValueError):
        return "?"
    for unit, s in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= s:
            return f"{int(d // s)}{unit} ago"
    return "just now"


def ask(btn, action, label, consequence, key="", extra="", go=None, danger=True, link=False, what=""):
    """A button that says what it will do before it does it: pressing it shows the consequence in place, with a
    second button that does it and a Cancel. No browser pop-up, and it works without JavaScript. consequence: HTML.
    what: the thing it acts on, for screen readers, where a list repeats the same button."""
    e = html.escape
    cls = "linkbtn" if link else f"btn sm {'danger' if danger else 'secondary'}"
    named = f" aria-label='{e(label)}: {e(what)}'" if what else ""
    return (f"<details class='cf'><summary class='{cls}'{named}>{e(label)}</summary>"
            f"<div class='cfb'><p>{consequence}</p><div class='cfa'>"
            + btn(action, go or label, key, extra=extra, small=True, danger=danger, primary=not danger)
            + "<a href='#' class='cfx' data-cancel>Cancel</a></div></div></details>")


def portal_btn(tok, base):
    def btn(action, label, key="", extra="", primary=True, small=False, attrs="", link=False, danger=False,
            what=""):
        """A one-button form. link=True: styled as a text link (a secondary choice inside a sentence).
        danger=True: outlined red, for actions that throw something away (pair it with a confirm in attrs).
        what: the thing it acts on, for screen readers, where a list repeats the same button."""
        e = html.escape
        cls = "linkbtn" if link else " ".join(c for c in ("sm" if small else "", "danger" if danger else
                                                          "" if primary else "secondary") if c)
        return f"""<form method="post" action="{base}/me" style="display:inline"{attrs}>
<input type="hidden" name="token" value="{tok}"><input type="hidden" name="action" value="{e(action)}">
<input type="hidden" name="key" value="{e(key)}">{extra}<button{f' class="{cls}"' if cls else ''}{f' aria-label="{e(label)}: {e(what)}"' if what else ''}>{e(label)}</button></form>"""
    btn.tok = tok
    return btn


def tok_of(btn):
    return getattr(btn, "tok", "")


class Slot:
    """The result area at the top of each card: empty, except in the card the button was pressed in."""

    def __init__(self, card="", body=""):
        self.card, self.body, self.used = card, body, False

    def __call__(self, cid):
        if cid == self.card and self.body and not self.used:
            self.used = True
            return f"<div class='out' data-out>{self.body}</div>"
        return "<div class='out' data-out></div>"


NO_SLOT = Slot()


def card_head(cid, title, cls="sec"):
    """The opening of a dashboard card; the caller closes it with </section></div>. `cid` is what links (#cid) and
    result slots call the card."""
    return f"<div class='blk' id='{cid}' data-card='{cid}'><h2>{title}</h2><section class='{cls}'>"


def meter_color(pct):
    return "var(--bad)" if pct > 90 else "var(--warn)" if pct > 70 else "var(--acc)"


def link_btn(href, label):
    return f"<a class='btn secondary sm' href='{href}'>{html.escape(label)}</a>"


def owner_link(base, title, label=None):
    """A link that opens Messages with a message to the owner already started (who, and what it's about)."""
    pw = sb.owner_account(CFG)
    label = label or ("Message the owner" + (f" ({pw.pw_name})" if pw else ""))
    q = urllib.parse.urlencode({"tab": "messages", "to": pw.pw_name if pw else "", "title": title[:60]})
    return f"<a href='{base}/me?{html.escape(q)}#messages'>{html.escape(label)}</a>"


CHECK = ("<svg class='ck' viewBox='0 0 12 12' width='12' height='12' aria-hidden='true'><path d='M2.5 6.3l2.3 2.3 4.7-5' "
         "fill='none' stroke='currentColor' stroke-width='1.9' stroke-linecap='round' stroke-linejoin='round'/></svg>")


def display_names(where):
    """account -> the name people use ("Grace"), from `box where` data."""
    return {p.get("user"): p.get("name") or p.get("user") for p in (where or {}).get("people") or []
            if isinstance(p, dict) and p.get("user")}


def hidden(tok, **kw):
    return f'<input type="hidden" name="token" value="{html.escape(tok)}">' + "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(str(v))}">' for k, v in kw.items())


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def notice(text, kind="ok"):
    """One-line result banner: icon + message, vertically centred. kind: ok | bad | busy (in progress)."""
    icon = {"ok": "<svg viewBox='0 0 12 12' width='11' height='11'><path d='M2.5 6.3l2.3 2.3 4.7-5' fill='none' "
                  "stroke='currentColor' stroke-width='1.9' stroke-linecap='round' stroke-linejoin='round'/></svg>",
            "bad": "<svg viewBox='0 0 12 12' width='11' height='11'><path d='M6 2.6v4' fill='none' stroke='currentColor' "
                   "stroke-width='1.9' stroke-linecap='round'/><circle cx='6' cy='9.1' r='1.1' fill='currentColor'/></svg>",
            "busy": ""}[kind]
    text = text[:1].upper() + text[1:]
    return f"<div class='note {kind}' role='status'><span class='ic' aria-hidden='true'>{icon}</span><p>{text}</p></div>"
