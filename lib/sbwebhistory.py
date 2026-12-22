"""The dashboard's History tab: find an old chat with an agent, read it, and go on with it. The data comes from the
person's own ~/me (lib/sbhistory.py), read by `box` running as them; this only draws it."""

import html
import re
import secrets
import threading
import time
import urllib.parse

import sbcommon as sb
from sbwebhtml import link_btn, notice, plural

E = html.escape
AGENTS = {"claude": "Claude", "claudepool": "Claude", "claude-sub": "Claude", "codex": "Codex", "opencode": "opencode",
          "antigravity": "Antigravity"}
WHEN = (("", "Any time"), ("day", "Last 24 hours"), ("week", "Last 7 days"), ("month", "Last 30 days"))
THREAD_RE = re.compile(r"t3-thread://v2/([0-9a-f-]{36})/([A-Za-z0-9:._%-]{1,300})")
SHORT = 420   # characters of a prompt the list shows before "Show all of it"


# Search words never go into an address: addresses end up in browser histories and in the logs of whatever carries the
# request to this site. The form posts them, and the address gets a random code that only this person can turn back.
WORDS = {}               # code -> (time, who id, words); in memory only
WORDS_S, WORDS_MAX = 7 * 86400, 5000
words_lock = threading.Lock()


def words_put(who_id, words):
    words = sb.printable(words).strip()[:200]
    if not words:
        return ""
    now = time.time()
    with words_lock:
        for k in [k for k, v in WORDS.items() if now - v[0] > WORDS_S] + list(WORDS)[:max(0, len(WORDS) - WORDS_MAX + 1)]:
            WORDS.pop(k, None)
        code = secrets.token_urlsafe(9)
        WORDS[code] = (now, who_id, words)
    return code


def words_get(code, who_id):
    """The words, "" when there are none, None when they aren't here any more (or are someone else's)."""
    if not code:
        return ""
    v = WORDS.get(code)
    return v[2] if v and v[1] == who_id and time.time() - v[0] <= WORDS_S else None


def search_url(base, form, who_id):
    """Where the posted search form (its fields) leads: the same tab with the words behind a code."""
    h = query({k: [v] for k, v in form.items() if k in ("show", "when", "project", "all", "chat")})
    kw = {"tab": "history", "chat": h["id"], "show": "prompts" if h["op"] == "prompts" else "", "when": h["when"],
          "project": h["project"], "all": "1" if h["all"] else "", "w": words_put(who_id, form.get("words") or "")}
    return f"{base}/me?" + urllib.parse.urlencode({k: v for k, v in kw.items() if v})


def query(q, who_id=""):
    """What ?tab=history was asked for, from the address (parse_qs). Everything is checked again where it is used."""
    words = words_get((q.get("w") or [""])[0], who_id)
    one = lambda k, n: sb.printable((q.get(k) or [""])[0])[:n]  # noqa: E731
    return {"op": "chat" if one("chat", 1) else "prompts" if one("show", 10) == "prompts" else "chats",
            "id": one("chat", 400), "q": words or "", "w": one("w", 20) if words else "", "lost": words is None, "when": one("when", 10), "project": one("project", 120),
            "all": one("all", 1) == "1", "page": one("page", 6), "at": one("at", 8)}


def href(base, **kw):
    q = {"tab": "history", **{k: v for k, v in kw.items() if v not in ("", None, False)}}
    return E(f"{base}/me?" + urllib.parse.urlencode(q))


def _keep(h):
    """The filters, to carry along in a link."""
    return {"w": h["w"], "when": h["when"], "project": h["project"], "all": "1" if h["all"] else ""}


def day(ts):
    """"Today", "Yesterday", "Thursday 18 December": the heading chats and prompts are grouped under."""
    t, now = time.localtime(ts), time.localtime()
    if t[:3] == now[:3]:
        return "Today"
    if t[:3] == time.localtime(time.time() - 86400)[:3]:
        return "Yesterday"
    return time.strftime("%A ", t) + str(t.tm_mday) + time.strftime(" %B" if t.tm_year == now.tm_year else " %B %Y", t)


def clock(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def where_line(c):
    return " · ".join(E(x) for x in (c.get("project"), AGENTS.get(c.get("agent"), c.get("agent")), c.get("box")) if x)


def marked(snippet):
    return E(snippet).replace("\x02", "<mark>").replace("\x03", "</mark>")


TABLE_RE = re.compile(r"((?:^[ \t]*\|[^\n]*\|[ \t]*$\n?){2,})", re.M)
RULE_RE = re.compile(r"[ \t]*\|(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*")


def rich(text):
    """An agent's Markdown as safe HTML: code, bold, headings, tables and web links. Anything else stays as it was written."""
    def inline(s):
        parts = re.split(r"(`[^`\n]+`)", s)
        for i, p in enumerate(parts):
            if i % 2:
                parts[i] = f"<code>{E(p[1:-1])}</code>"
                continue
            p = E(p)
            p = re.sub(r"\[([^\]\n]{1,300})\]\((https?://[^\s)]{1,2000})\)",
                       r"<a href='\2' target='_blank' rel='noopener noreferrer'>\1</a>", p)
            p = re.sub(r"\[([^\]\n]{1,300})\]\((?!https?:)[^\s)]{1,2000}\)", r"\1", p)  # a file or thread: not a web page
            parts[i] = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", p)
        return "".join(parts)

    def table(rows):
        rows = [[inline(c.strip()) for c in r.strip().strip("|").split("|")] for r in rows]
        head = "".join(f"<th>{c}</th>" for c in rows[0])
        return (f"<div class='tw'><table><thead><tr>{head}</tr></thead><tbody>"
                + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows[1:]) + "</tbody></table></div>")
    out = []
    for i, block in enumerate(re.split(r"^```[^\n]*\n(.*?)(?:^```[ \t]*$|\Z)", text or "", flags=re.S | re.M)):
        if i % 2:
            out.append(f"<pre>{E(block.rstrip())}</pre>")
            continue
        for part in TABLE_RE.split(block):
            rows = part.strip("\n").split("\n")
            if len(rows) > 1 and RULE_RE.fullmatch(rows[1]):
                out.append(table(rows[:1] + rows[2:]))
            elif part.strip():
                lines = [re.sub(r"^#{1,6} +(.*)$", r"**\1**", ln.replace("**", "")) if ln.startswith("#") else ln for ln in rows]
                out.append("<div class='tx'>" + inline("\n".join(lines)) + "</div>")
    return "".join(out)


def search_form(h, base, tok, fields, inner):
    return (f"<form class='hf' method='post' action='{base}/me' role='search'><input type='hidden' name='token' "
            f"value='{E(tok)}'><input type='hidden' name='action' value='history-search'>"
            + "".join(f"<input type='hidden' name='{k}' value='{E(v)}'>" for k, v in fields.items() if v) + inner + "</form>"
            + ("<p class='sub'>That search is too old to show again. Type the words once more.</p>" if h.get("lost") else ""))


def finder(h, res, base, tok):
    """The search card: words, chats or only your prompts, when, which project."""
    prompts = h["op"] == "prompts"
    k = _keep(h)
    seg = "".join(f"<a href='{href(base, **dict(k, show=s))}'{' class=on aria-current=true' if on else ''}>{t}</a>"
                  for s, t, on in (("", "Chats", not prompts), ("prompts", "Your prompts", prompts)))

    def pick(name, label, opts, cur):
        return (f"<select name='{name}' aria-label='{label}' onchange='this.form.requestSubmit()'>"
                + "".join(f"<option value='{E(v)}'{' selected' if v == cur else ''}>{E(t)}</option>" for v, t in opts)
                + "</select>")
    names = res.get("projects") or []
    if h["project"] and h["project"] not in names:
        names = [h["project"]] + names
    return search_form(
        h, base, tok, {"show": "prompts" if prompts else "", "all": "1" if h["all"] else ""},
        f"<div class='hq'><input type='search' name='words' value='{E(h['q'])}' aria-label='Search your chats' "
        f"placeholder='{'Search what you asked' if prompts else 'Search your chats'}' autocomplete='off'>"
        "<button>Search</button></div>"
        f"<div class='hr'><div class='seg' role='group' aria-label='What to look through'>{seg}</div>"
        + pick("when", "When", WHEN, h["when"])
        + (pick("project", "Project", [("", "All projects")] + [(n, n) for n in names], h["project"]) if names else "")
        + "</div>")


def pager(h, res, base, **more):
    """Newer / Older under a list."""
    page, k = res.get("page") or 1, dict(_keep(h), **more)
    a = f"<a class='btn secondary sm' href='{href(base, **dict(k, page=page - 1))}'>Newer</a>" if page > 1 else ""
    b = f"<a class='btn secondary sm' href='{href(base, **dict(k, page=page + 1))}'>Older</a>" if res.get("more") else ""
    return f"<nav class='hp' aria-label='Pages'>{a}{b}</nav>" if a or b else ""


def grouped(items, ts, row):
    """Rows under day headings."""
    out, cur = [], None
    for i, it in enumerate(items):
        d = day(it[ts])
        if d != cur:
            out.append(("</ul>" if cur else "") + f"<h3 class='hd'>{d}</h3><ul class='hl'>")
            cur = d
        out.append(row(i, it))
    return "".join(out) + ("</ul>" if cur else "")


def nothing(h, res, base):
    if res.get("empty"):
        return ("<h3>No chats yet</h3><p>Chats with your agents show up here by themselves, about 15 minutes after you "
                f"start one.</p><p>{link_btn(base + '/me?tab=home', 'Start on Home')}</p>")
    filtered = any((h["q"], h["when"], h["project"]))
    show = "prompts" if h["op"] == "prompts" else ""
    return ("<h3>Nothing found</h3><p>" + ("Try fewer or other words, or look at any time and all projects." if filtered else
                                          "None of the saved chats were started by you.") + "</p>"
            + (f"<p><a class='btn secondary sm' href='{href(base, show=show)}'>Clear the search</a></p>" if filtered else ""))


def chat_list(h, res, base):
    def row(_, c):
        name = c.get("title") or c.get("first") or "Untitled chat"
        # a name like "Fix the login page" says enough; without one the first prompt is the name
        sub = [where_line(c), plural(c.get("prompts") or 0, "prompt"), clock(c["ended"])]
        if c.get("hits"):
            sub.insert(0, "1 match" if c["hits"] == 1 else f"{c['hits']} matches")
        to = href(base, chat=c["id"], at=c.get("at"), **_keep(h)) + ("#found" if c.get("hits") else "")
        peek = marked(c["snippet"]) if c.get("snippet") else E((c.get("first") or "")[:200]) if c.get("title") else ""
        return (f"<li><a class='ht' href='{to}'>{E(name[:140])}</a>"
                + (f"<p class='hs'>{peek}</p>" if peek else "")
                + f"<p class='sub'>{' · '.join(x for x in sub if x)}</p></li>")
    more = (f"<a href='{href(base, **dict(_keep(h), all=''))}'>Show only chats you started</a>" if h["all"] else
            f"<a href='{href(base, **dict(_keep(h), all='1'))}'>Include chats your agents started</a>")
    if not res["items"]:
        return nothing(h, res, base) + ("" if res.get("empty") else f"<p class='sub'>{more}</p>")
    capped = ("<p class='sub'>That's a very common word, so only the newest matches are here. Add another word to look "
              "further back.</p>") if res.get("capped") else ""
    return (f"<p class='sub hc'>{plural(res['total'], 'chat')}{' found' if h['q'] else ''} · {more}</p>{capped}"
            + grouped(res["items"], "ended", row) + pager(h, res, base))


def prompt_list(h, res, base):
    def row(i, p):
        text, long_ = p["text"], len(p["text"]) > SHORT
        body = (f"<details class='hm'><summary><span class='tx'>{E(text[:SHORT])}…</span> <span class='lk'>Show all of it</span>"
                f"</summary><div class='tx'>{E(text)}</div></details>") if long_ else f"<div class='tx'>{E(text)}</div>"
        sub = [E(x) for x in (p.get("project"), clock(p["ts"]), f"sent {p['times']} times" if p["times"] > 1 else "") if x]
        return (f"<li>{body}<textarea hidden id='pr-{i}' aria-label='Prompt'>{E(text)}</textarea><div class='hb'>"
                f"<button type='button' class='secondary sm' data-copy='pr-{i}'>Copy</button>"
                f"<a href='{href(base, chat=p['chat'], at=p['at'], when=h['when'], project=h['project'])}#found'>{E((p.get('title') or 'Open the chat')[:80])}</a>"
                f"<span class='sub'>{' · '.join(sub)}</span></div></li>")
    if not res["items"]:
        return nothing(h, res, base)
    return (f"<p class='sub hc'>{plural(res['total'], 'prompt')}{' found' if h['q'] else ''}</p>"
            + grouped(res["items"], "ts", row) + pager(h, res, base, show="prompts"))


def go_on_prompt(c):
    """What to paste into a new chat so its agent has read the old one first."""
    name = c.get("title") or (c.get("first") or "")[:80] or "an earlier chat"
    return (f"Let's go on with an earlier chat of mine: \"{name}\" ({day(c['ended'])}, on {c['box']}).\n"
            f"First read it: run `box me show '{c['id']}'`. Check what has changed since then, because files and "
            "branches may have moved on. Then tell me in a few lines where we left off, and wait for what I want next.")


def go_on(c, base, gate):
    """The two ways back into a chat: the T3 thread itself, or a new chat that has read this one."""
    m = THREAD_RE.fullmatch(c.get("link") or "")
    t3 = (f"<a class='btn sm' href='/_box/app?thread={E(urllib.parse.quote(m.group(1) + '/' + m.group(2), safe=''))}'>"
          "Open in T3</a>") if m and gate else ""
    return (f"<div class='acts hgo'>{t3}<details class='sdet'><summary class='btn sm{' secondary' if t3 else ''}'>"
            "Continue in a new chat</summary><div class='sdb'><p>Copy this into a new chat, with any agent. It reads this chat first, then "
            f"goes on from there.</p><textarea class='prompt' id='go-on' readonly aria-label='Prompt for the new chat'>"
            f"{E(go_on_prompt(c))}</textarea><div class='acts'><button type='button' class='sm' data-copy='go-on'>Copy</button>"
            + ("<a class='btn secondary sm' href='/_box/app'>Open T3</a>" if gate else "") + "</div></div></details></div>")


def turn(t, res, h):
    here = res.get("at") == t["n"]
    who = "Another agent or T3" if t["auto"] else "You"
    if t["auto"] and t["asked"]:
        said = (f"<details class='hm'><summary><span class='lk'>{who} wrote to this chat</span></summary>"
                f"<div class='tx'>{E(t['asked'])}</div></details>")
    else:
        said = f"<div class='tx'>{E(t['asked'])}</div>" if t["asked"] else ""
    if t.get("asked_cut"):
        said += "<p class='sub'>The rest is too long to show here.</p>"
    work = ""
    if t["work"]:
        rows = "".join(f"<li class='nt'>{rich(x['note'])}</li>" if "note" in x else
                       f"<li><b>{E(x['step'])}</b> <span class='mono'>{E(x['text'])}</span>"
                       + (" <span class='pill bad'>Failed</span>" if x["bad"] else "") + "</li>" for x in t["work"])
        label = f"Worked on it: {plural(t['steps'], 'step')}" if t["steps"] else "What it wrote on the way"
        work = (f"<details class='hw'{' open' if t.get('found_in_work') else ''}><summary>{label}</summary><ul>{rows}</ul>"
                + (f"<p class='sub'>And {t['work_more']} more.</p>" if t["work_more"] else "") + "</details>")
    ans = f"<div class='ans'>{rich(t['answer'])}</div>" if t["answer"] else ""
    if t.get("answer_cut"):
        ans += "<p class='sub'>The rest is too long to show here.</p>"
    return (f"<article class='turn{' hit' if t['found'] else ''}'{' id=found' if here else ''}>"
            + (f"<div class='ask'><p class='sub'>{who} · {day(t['ts'])} {clock(t['ts'])}</p>{said}</div>" if said else "")
            + work + ans + "</article>")


def chat_view(h, res, base, gate, tok):
    c = res["chat"]
    name = c.get("title") or c.get("first") or "Untitled chat"
    k = dict(_keep(h), chat=c["id"])
    found = ""
    if h["q"]:
        n = res.get("found") or []
        per = res.get("per_page") or 20
        at = [f"<a href='{href(base, **dict(k, page=(i - 1) // per + 1))}'>{i}</a>" for i in n[:12]]
        found = (f"<p class='sub'>Found in {plural(len(n), 'place')}: message " + ", ".join(at)
                 + (" and more" if len(n) > 12 else "") + "</p>") if n else "<p class='sub'>Not found in this chat.</p>"
    page, pages = res["page"], res["pages"]
    nav = ""
    if pages > 1:
        nav = ("<nav class='hp' aria-label='Pages'>"
               + (f"<a class='btn secondary sm' href='{href(base, **dict(k, page=page - 1))}'>Earlier</a>" if page > 1 else "")
               + f"<span class='sub'>Page {page} of {pages}</span>"
               + (f"<a class='btn secondary sm' href='{href(base, **dict(k, page=page + 1))}'>Later</a>" if page < pages else "")
               + "</nav>")
    turns = "".join(turn(t, res, h) for t in res["turns"]) or "<p>Nothing was said in this chat.</p>"
    return (f"<p class='hback'><a href='{href(base, **_keep(h))}'>{'Back to the results' if h['q'] else 'All chats'}</a></p>"
            f"<h2 class='hn'>{E(name[:200])}</h2><p class='sub'>{where_line(c)} · {day(c['started'])} {clock(c['started'])} · "
            f"{plural(c.get('prompts') or 0, 'prompt')}</p>{go_on(c, base, gate)}"
            + search_form(h, base, tok, {"chat": c["id"], "when": h["when"], "project": h["project"], "all": "1" if h["all"] else ""},
                          "<div class='hq'><input type='search' name='words' "
                          f"value='{E(h['q'])}' aria-label='Search in this chat' placeholder='Search in this chat' autocomplete='off'>"
                          "<button class='secondary'>Search</button></div>")
            + f"{found}{nav}<div class='turns'>{turns}</div>{nav}")


def history_section(h, res, base, gate, tok=""):
    """The whole tab. h: query(); res: what `box _portal history` answered; tok: the page's form token."""
    if not res.get("ok"):
        back = f"<p><a class='btn secondary sm' href='{href(base)}'>All chats</a></p>"
        body = notice(E(str(res.get("error") or "Couldn't load your history. Try again in a minute.")), "bad") + back
    elif h["op"] == "chat":
        body = chat_view(h, res, base, gate, tok)
    else:
        body = finder(h, res, base, tok) + (prompt_list if h["op"] == "prompts" else chat_list)(h, res, base)
    # no data-card: a search loads its own page, so Back and reload work
    return f"<div class='blk' id='history'><section class='sec hist'>{body}</section></div>"
