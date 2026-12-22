"""Reading ~/me/agents.db (lib/sbme.py) the way a person looks for an old chat: the chats they had, their own prompts,
one chat in order, and a way to go on with it. Behind the dashboard's History tab and `box me chats|prompts|show`.

Read-only: nothing here writes to the database. Runs as the account whose history it is.

Most saved sessions aren't chats a person had: agents start other agents, tests start agents, and tools run the same
prompt hundreds of times. `mine` tells them apart by how a session began (AUTO), where it ran (a temp folder) and whether
the same opening was used again and again. Everything stays findable with everyone=True.
"""

import os
import re
import sqlite3
import time
from collections import Counter

import sbcommon as sb
import sbme

PER_PAGE = 30
TURNS_PER_PAGE = 20
TEXT_MAX = 20000          # characters of one message a page shows
HITS_MAX = 5000           # newest matches a search looks at (a word like "the" is in nearly every message)
STEPS_MAX = 60            # steps listed per turn
REPEATED = 5              # this many one-prompt sessions with the same opening are a tool's, not a person's
TWIN_S = 180              # a T3 thread and its agent's own transcript start within this
MARK = ("\x02", "\x03")   # around a found word in a snippet; the page turns them into <mark>

# how a message an agent or T3 itself wrote begins; people's own never do
AUTO = re.compile(r"\s*(\[T3 Code: |Delegated task node:|Context handoff \(|This session is being continued from a previous|"
                  r"# AGENTS\.md instructions|<[a-z][a-z_-]+[ >]|Act as the [\w -]{1,30}sub-?agent|"
                  r"Note: the T3 server restarted|Caveat: The messages below)")
REF = re.compile(r"\[(?:Thread|Image|File): ([^\];]{1,200}); ref=[^\]]{1,120}\]|\[([^\]]{1,200})\]\(t3-(?:context|thread)://[^)]{1,300}\)")
AGENT_THREAD = ("thread:", "mcp:")   # ids of T3 threads an agent started; a person's are plain uuids
TMP = ("/tmp/", "/var/tmp/", "/private/tmp/", "/private/var/folders/")
DAYS = {"day": 1, "week": 7, "month": 31}


def clean(text):
    """A message as its writer saw it: T3's references to threads and pictures become their titles."""
    return REF.sub(lambda m: m.group(1) or m.group(2), text or "").strip()


def project(cwd):
    """The project's name from the folder a chat ran in ("" = none: the home folder, T3's scratch folders, a temp folder)."""
    p = [x for x in (cwd or "").split("/") if x]
    if ".t3" in p:
        p = p[p.index(".t3") + 1:]
        return p[1] if len(p) > 1 and p[0] in ("worktrees", "projects") else ""
    if p[:1] == ["tmp"] or len(p) < 3 or p[0] not in ("home", "Users"):
        return ""
    p = p[2:]
    if p[0] in ("projects", "Projects", "code", "Code", "src", "dev", "Documents") and len(p) > 1:
        p = p[1:]
    return "" if p[0].startswith(".") else p[0]


def match(words):
    """A person's search words as an FTS5 query: every word must be there, "quoted words" as a phrase, the last word may be
    half typed. "" when there is nothing to search for."""
    out = [(True, q) if q else (False, w) for q, w in re.findall(r'"([^"]+)"|([^\s"]+)', words or "")]
    out = [(ph, " ".join(re.findall(r"\w+", t))) for ph, t in out]
    out = [(ph, t) for ph, t in out if t][:12]
    return " ".join(f'"{t}"' + ("*" if i == len(out) - 1 and not ph else "") for i, (ph, t) in enumerate(out))


def db(home):
    path = sbme.db_path(home)
    if not os.path.exists(path):
        return None
    con = sbme.connect(path, readonly=True)
    con.row_factory = sqlite3.Row
    return con


def chats(con):
    """{session id: chat} of every top-level session, with `mine`. One T3 thread can be here twice (its agent's own
    transcript and T3's copy): the transcript stays and gets the thread's link."""
    rows = con.execute(
        "SELECT s.id,s.box,s.agent,s.session,s.cwd,s.title,s.started,s.ended,s.prompts,s.tool_calls,"
        "(SELECT substr(m.text,1,400) FROM messages m WHERE m.sid=s.id AND m.role='user' ORDER BY m.seq LIMIT 1) AS first "
        "FROM sessions s WHERE s.agent NOT LIKE '%-sub' AND coalesce(s.parent,'')=''").fetchall()
    has_t3 = con.execute("SELECT 1 FROM sqlite_master WHERE name='t3_threads'").fetchone()
    threads = {}  # session id -> its T3 thread. By the thread's own `sid`: a T3 that moved here from another machine has its
    # threads saved under this one, while the sessions keep the name of the machine they ran on
    if has_t3:
        for t in con.execute("SELECT box,thread_id,native_id,sid,title,link FROM t3_threads WHERE deleted IS NULL"):
            if t["sid"]:
                threads[t["sid"]] = t
        for t in list(threads.values()):  # a provider without transcripts of its own can run Claude Code: that one's here
            if t["native_id"]:
                threads.setdefault(f"{t['sid'].split(':')[0]}:claude:{t['native_id']}", t)
    out, near = {}, {}
    openings = Counter(re.sub(r"\d+", "", r["first"] or "")[:40] for r in rows if (r["prompts"] or 0) <= 1)
    for r in sorted(rows, key=lambda r: r["agent"] not in ("claude", "codex")):  # transcripts before T3's copies
        first = r["first"] or ""
        t = threads.get(r["id"])
        title = r["title"] or (t["title"] if t else "") or ""
        c = {"id": r["id"], "box": r["box"] or "", "agent": r["agent"] or "", "title": clean(title), "first": clean(first),
             "project": project(r["cwd"]), "started": r["started"] or 0, "ended": r["ended"] or r["started"] or 0,
             "prompts": r["prompts"] or 0, "steps": r["tool_calls"] or 0, "link": (t["link"] if t else "") or ""}
        c["mine"] = bool(first) and not AUTO.match(first) and not ((r["cwd"] or "") + "/").startswith(TMP) \
            and not (t["thread_id"] if t else r["session"] or "").startswith(AGENT_THREAD) \
            and (bool(title) or (r["prompts"] or 0) > 1 or openings[re.sub(r"\d+", "", first)[:40]] < REPEATED)
        own = out.get(f"{r['box']}:claude:{t['native_id']}") if t and t["native_id"] != r["session"] else None
        if own:  # T3's copy of a transcript that is here already
            own["link"] = own["link"] or c["link"]
            continue
        if title:
            key = (r["box"], title, r["cwd"])
            twin = next((x for x in near.get(key, ()) if abs(x["started"] - c["started"]) < TWIN_S), None)
            if twin and r["agent"] not in ("claude", "codex"):
                twin["link"] = twin["link"] or c["link"]
                continue
            near.setdefault(key, []).append(c)
        out[r["id"]] = c
    return out


def _wanted(con, everyone, when, proj):
    """(the chats these filters leave, the person's projects with the most used first)"""
    pool = [c for c in chats(con).values() if everyone or c["mine"]]
    names = [n for n, _ in Counter(c["project"] for c in pool if c["project"]).most_common(40)]
    since = time.time() - DAYS[when] * 86400 if when in DAYS else 0
    return {c["id"]: c for c in pool if c["ended"] >= since and (not proj or c["project"] == proj)}, names


def _page(rows, page):
    page = max(1, min(int(page or 1), 100000))
    return rows[(page - 1) * PER_PAGE:page * PER_PAGE], page, len(rows) > page * PER_PAGE


def _snippet(con, q, rowid):
    r = con.execute("SELECT snippet(messages_fts,0,?,?,'…',26) FROM messages_fts WHERE messages_fts MATCH ? AND rowid=?",
                    (*MARK, q, rowid)).fetchone()
    return " ".join(clean(r[0]).split()) if r else ""


def find_chats(home, words="", everyone=False, when="", proj="", page=1):
    """The person's chats, last used first; with words, the chats that say them (or are titled so), and where."""
    con = db(home)
    if not con:
        return {"ok": True, "empty": True, "items": [], "projects": [], "total": 0, "page": 1, "more": False}
    pool, names = _wanted(con, everyone, when, proj)
    q, hits, looked = match(words), {}, 0
    if q:
        for r in con.execute("SELECT m.id,m.sid,m.seq,m.role FROM (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? "
                             "ORDER BY rowid DESC LIMIT ?) f CROSS JOIN messages m ON m.id=f.rowid "
                             "ORDER BY m.sid,m.seq", (q, HITS_MAX)):
            looked += 1
            if r["sid"] in pool and r["role"] != "thinking":
                h = hits.setdefault(r["sid"], {"n": 0, "seq": r["seq"], "row": r["id"]})
                h["n"] += 1
        said = [w.lower() for w in re.findall(r"\w+", words)]
        pool = {i: c for i, c in pool.items() if i in hits or all(w in c["title"].lower() for w in said)}
    rows = sorted(pool.values(), key=lambda c: -c["ended"])
    items, page, more = _page(rows, page)
    for c in items:
        h = hits.get(c["id"])
        if h:
            c.update(hits=h["n"], at=h["seq"], snippet=_snippet(con, q, h["row"]))
    con.close()
    return {"ok": True, "items": items, "projects": names, "total": len(rows), "page": page, "more": more,
            "capped": looked >= HITS_MAX}


def find_prompts(home, words="", when="", proj="", page=1):
    """What the person typed, newest first; the same prompt sent again shows once, with how often."""
    con = db(home)
    if not con:
        return {"ok": True, "empty": True, "items": [], "projects": [], "total": 0, "page": 1, "more": False}
    pool, names = _wanted(con, False, when, proj)
    q = match(words)
    sql = ("SELECT m.sid,m.seq,m.ts,m.text FROM messages_fts f JOIN messages m ON m.id=f.rowid "
           "WHERE messages_fts MATCH ? AND m.role='user'") if q else \
        "SELECT m.sid,m.seq,m.ts,m.text FROM messages m WHERE m.role='user' AND ?=''"
    seen = {}
    for r in con.execute(sql, (q,)):
        if r["sid"] not in pool or AUTO.match(r["text"] or ""):
            continue
        text = clean(r["text"])
        if not text:
            continue
        p = seen.get(text)
        ts = r["ts"] or 0
        if not p:
            p = seen[text] = {"times": 0, "ts": -1}
        p["times"] += 1
        if ts > p["ts"]:
            c = pool[r["sid"]]
            p.update(ts=ts, text=text[:TEXT_MAX], chat=r["sid"], at=r["seq"], title=c["title"] or c["first"][:80],
                     project=c["project"], box=c["box"])
    con.close()
    rows = sorted(seen.values(), key=lambda p: -p["ts"])
    items, page, more = _page(rows, page)
    return {"ok": True, "items": items, "projects": names, "total": len(rows), "page": page, "more": more}


def _turns(con, sid):
    """The chat as turns: who asked, what they said, the notes and steps on the way, and the answer it ended with."""
    rows = [dict(r) for r in con.execute(
        "SELECT seq,ts,role,text,NULL AS name,0 AS bad FROM messages WHERE sid=? AND role IN ('user','assistant') "
        "UNION ALL SELECT seq,ts,'step',input,name,is_error FROM tool_calls WHERE sid=? ORDER BY 1", (sid, sid))]
    turns = []
    for r in rows:
        if r["role"] == "user" or not turns:
            auto = r["role"] != "user" or bool(AUTO.match(r["text"] or ""))
            turns.append({"seq": r["seq"], "ts": r["ts"] or 0, "auto": auto, "work": [],
                          "asked": clean(r["text"]) if r["role"] == "user" else ""})
            if r["role"] == "user":
                continue
        turns[-1]["work"].append(r)
    for t in turns:
        last = next((i for i in range(len(t["work"]) - 1, -1, -1) if t["work"][i]["role"] == "assistant"), None)
        end = t["work"].pop(last) if last is not None else None
        t["answer"], t["answer_seq"] = (end["text"], end["seq"]) if end else ("", None)
        t["steps"] = sum(1 for x in t["work"] if x["role"] == "step")
    return turns


def _sid(con, ident):
    """A session id from what a person or agent has: the whole id, the agent's own session id, or the start of it."""
    ident = str(ident or "").strip()
    r = con.execute("SELECT id FROM sessions WHERE id=? OR session=? LIMIT 1", (ident, ident)).fetchone()
    if not r and re.fullmatch(r"[0-9a-f-]{8,36}", ident):
        got = con.execute("SELECT id FROM sessions WHERE session>=? AND session<? LIMIT 2", (ident, ident + "~")).fetchall()
        r = got[0] if len(got) == 1 else None
    return r["id"] if r else None


def site_env(home, cfg=None):
    """The environment id of the T3 that "Open T3" on the website leads this account to: their own, or for the owner the one
    OWNER_SITE_T3 names (its folder is another home of theirs). "" when it can't be read: then no chat gets a link."""
    try:
        site = sb.owner_site_t3(cfg)[1] if cfg and getattr(sb.owner_account(cfg), "pw_uid", None) == os.getuid() else None
        with open(os.path.join(site or home, ".t3", "userdata", "environment-id")) as f:
            return f.read(200).strip()
    except OSError:
        return ""


def read_chat(home, ident, page=0, at=None, words=""):
    """One chat, TURNS_PER_PAGE turns at a time. at: open the page holding this message. words: mark the turns that say
    them, and say how many there are."""
    con = db(home)
    sid = _sid(con, ident) if con else None
    if not sid:
        if con:
            con.close()
        return {"ok": False, "error": "That chat isn't in your history."}
    every = chats(con)
    chat = every.get(sid)
    if not chat:  # a subagent's session, or T3's copy of one that is here
        r = con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        chat = {"id": sid, "box": r["box"] or "", "agent": r["agent"] or "", "title": clean(r["title"]), "first": "",
                "project": project(r["cwd"]), "started": r["started"] or 0, "ended": r["ended"] or 0,
                "prompts": r["prompts"] or 0, "steps": r["tool_calls"] or 0, "link": "", "mine": False}
    turns = _turns(con, sid)
    q = match(words)
    found = {r[0] for r in con.execute(
        "SELECT m.seq FROM messages_fts f JOIN messages m ON m.id=f.rowid WHERE messages_fts MATCH ? AND m.sid=? "
        "AND m.role!='thinking'", (q, sid))} if q else set()
    con.close()
    for i, t in enumerate(turns):
        t["n"] = i + 1
        t["found"] = bool(found & ({t["seq"], t["answer_seq"]} | {x["seq"] for x in t["work"]}))
        t["found_in_work"] = bool(found & {x["seq"] for x in t["work"] if x["role"] == "assistant"})
    pages = max(1, -(-len(turns) // TURNS_PER_PAGE))
    if at is not None:
        n = max([i for i, t in enumerate(turns) if t["seq"] <= at] or [0])
        page, at = n // TURNS_PER_PAGE + 1, n + 1
    page = max(1, min(int(page or 1), pages))
    out = []
    for t in turns[(page - 1) * TURNS_PER_PAGE:page * TURNS_PER_PAGE]:
        for k in ("asked", "answer"):
            t[k + "_cut"], t[k] = len(t[k]) > TEXT_MAX, t[k][:TEXT_MAX]
        work, t["work_more"] = t["work"][:STEPS_MAX], max(0, len(t["work"]) - STEPS_MAX)
        t["work"] = [{"note": clean(x["text"])[:2000]} if x["role"] == "assistant" else
                     {"step": x["name"] or "", "text": " ".join((x["text"] or "").split())[:200], "bad": bool(x["bad"])}
                     for x in work]
        out.append(t)
    return {"ok": True, "chat": chat, "turns": out, "page": page, "pages": pages, "total": len(turns),
            "found": [t["n"] for t in turns if t["found"]][:200], "per_page": TURNS_PER_PAGE, "at": at}


def answer(home, req, env=None):
    """The History tab's question (box _portal history): {"op": "chats"|"prompts"|"chat", ...}. env: site_env(); a chat in
    another T3 loses its link, because the website would look for it in the wrong one."""
    text = lambda k, n: str(req.get(k) or "")[:n]  # noqa: E731
    num = lambda k: int(req[k]) if str(req.get(k) or "").isdigit() and len(str(req[k])) < 9 else None  # noqa: E731
    try:
        if req.get("op") == "chat":
            res = read_chat(home, text("id", 400), num("page") or 0, num("at"), text("q", 200))
            if res["ok"] and env is not None and not (env and res["chat"]["link"].startswith(f"t3-thread://v2/{env}/")):
                res["chat"]["link"] = ""
            return res
        kw = {"when": text("when", 10), "proj": text("project", 120), "page": num("page") or 1}
        if req.get("op") == "prompts":
            return find_prompts(home, text("q", 200), **kw)
        return find_chats(home, text("q", 200), everyone=bool(req.get("all")), **kw)
    except sqlite3.Error:  # not why: SQLite's message can repeat the search words
        return {"ok": False, "error": "Your history is being updated. Try again in a minute."}


def as_text(res, full=False):
    """read_chat() for an agent that goes on with the chat (box me show): the prompts and the answers, plus with full=True
    the notes and steps between them."""
    c = res["chat"]
    day = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))  # noqa: E731
    out = [f"# {c['title'] or c['first'][:80] or 'Untitled chat'}",
           f"{c['agent']} on {c['box']}, {day(c['started'])} to {day(c['ended'])}"
           + (f", project {c['project']}" if c["project"] else "") + (f", T3 thread {c['link']}" if c["link"] else ""),
           f"Turns {res['turns'][0]['n']} to {res['turns'][-1]['n']} of {res['total']}, page {res['page']} of {res['pages']}"
           if res["turns"] else "Nothing was said in it."]
    for t in res["turns"]:
        out.append(f"\n## {t['n']}. " + ("Another agent or T3" if t["auto"] else "The user") + f", {day(t['ts'])}\n{t['asked']}")
        if full:
            out += [f"  - {x['note']}" if "note" in x else f"  * {x['step']}: {x['text']}" + (" (failed)" if x["bad"] else "")
                    for x in t["work"]]
        elif t["steps"]:
            out.append(f"({t['steps']} steps; --full lists them)")
        if t["answer"]:
            out.append(f"\n### Agent\n{t['answer']}")
    return "\n".join(out)
