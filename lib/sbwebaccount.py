"""The Account tab's cards (lib/sharedbox-web): AI accounts on each machine, skills, projects, the archive, problem
reports, and terminal access."""

import html
import json
import re
import time

import sbcommon as sb
import sbconnect
import sbwebcore as core
from sbwebcore import ARCHIVE_RE, CFG, PROJECT_RE, PUBLIC, here_name
from sbwebhtml import NO_SLOT, ago_text, ask, card_head, hidden, owner_link, plural, portal_btn, safe_url


def archive_date(p):
    """"on Dec 3" for a {"name", "on"} pending-archive entry (the janitor's usage.json), "" if it has no date."""
    try:
        return "on " + time.strftime("%b %-d", time.localtime(float(p.get("on"))))
    except (TypeError, ValueError, AttributeError):
        return ""


def pending_archive(name):
    """[{"name", "on"}] of this person's projects due to move to the archive: newer janitors write the date
    ("pending"), older ones only the names."""
    u = (((sb.read_json(sb.USAGE, {}) or {}).get("users") or {}).get(name) or {})
    rows = [p for p in u.get("pending") or [] if isinstance(p, dict) and PROJECT_RE.fullmatch(str(p.get("name") or ""))]
    return rows or [{"name": str(p)} for p in u.get("pending_deletions") or [] if PROJECT_RE.fullmatch(str(p))]


AGY_T3 = ("To use Gemini in T3, open T3's Settings &gt; Providers &gt; Antigravity (Google's agent), turn it on and sign in once more: "
          "T3 keeps its own sign-in.")


def owner_login_rows(st, logins, btn):
    """The owner GitHub row (Claude, ChatGPT and Google are in the per-machine table above it)."""
    g = logins.get("gh")
    if not g:
        return []
    who = (st.get("accounts") or {}).get("gh") or ""
    if g.get("ok"):
        return [("GitHub", '<span class="dot ok"></span>Connected' + (f" as {html.escape(who)}" if who else "")
                 + ". Your agents save code there.", "")]
    return [("GitHub", '<span class="dot"></span>Not connected. Your agents use GitHub to save code online.',
             btn("login", "Connect GitHub", "gh", primary=False, small=True))]


def issues_row(st, btn):
    """(label, description, action) for "Problem reports": what's sent, to whom, and a switch."""
    on = bool(st.get("issues_on"))
    what = ("When something about the machine slows your agent down, it writes a one-line note (what happened, "
            "how it got around it, what it cost) for the owner, who fixes what they can. Never your code, files or "
            "chats.")
    return ("Problem reports", ('<span class="dot ok"></span>On. ' if on else '<span class="dot"></span>Off. ') + what,
            btn("issues", "Turn off" if on else "Turn on", "", f"<input type='hidden' name='op' value='{'off' if on else 'on'}'>",
                primary=False, small=True))


PEER_LABEL = {"t3connect": "the T3 app", "codex": "ChatGPT"}
ACCOUNT_LABEL = {"claude": "Claude", "codex": "ChatGPT", "antigravity": "Google Gemini"}


def ai_accounts_section(st, logins, btn, tok, base, slot=None):
    """The Account tab's "AI accounts on each machine": machines down the side, Claude / ChatGPT / Google across,
    the account signed in on each (each machine may have a different one), and Sign in / Sign out in each cell.
    This machine's cells use the normal logins; the others go through `box _portal peer-*` over SSH."""
    e = html.escape
    keys = [k for k in ACCOUNT_LABEL if k in logins]
    if not keys:
        return ""
    here = here_name()
    acc_here = st.get("accounts") or {}
    peers = {b: v for b, v in (st.get("boxes") or {}).items() if isinstance(v, dict)}
    multi = bool(peers)
    # which subscription each machine uses, per provider: machines in one group share a sign-in ("" = shared)
    def groups_of(k):
        fallback = st.get("claude_group") or (here if st.get("claude_own") else "") if k == "claude" else ""
        out = {here: str((st.get("account_groups") or {}).get(k, fallback))}
        for b, v in peers.items():
            if v.get("ssh"):
                ag = v.get("account_groups") if isinstance(v.get("account_groups"), dict) else {}
                out[b] = str(ag.get(k, (v.get("claude_group") or "") if k == "claude" else b))
        return out
    groups = {k: groups_of(k) for k in keys}

    def mates(k, b):
        """The other machines on this one's subscription, when it's one they picked (not the shared account)."""
        g = groups[k].get(b, "")
        return sorted(m for m, mg in groups[k].items() if g and m != b and mg == g)

    def share_form(k, b, is_here):
        gs = groups[k]
        g = gs.get(b, "")
        others = {}  # one "Same as ..." per other group, named by its machines
        for m, mg in sorted(gs.items()):
            if m != b and mg != g:
                others.setdefault(mg, []).append(m)
        same = mates(k, b)
        shared = others.pop("", None)  # the shared group has its own entry
        if not g:
            cur = "all"
        elif same:
            cur = same[0]
            others[g] = same
        else:
            cur = "none"
        opts = [("all", "Shared account" + (f" ({', '.join(shared)})" if shared else ""))] \
            + [(ms[0], "Same as " + ", ".join(ms)) for ms in others.values()] + [("none", "Its own account")]
        sel = "".join(f"<option value='{e(v)}'{' selected' if v == cur else ''}>{e(t)}</option>" for v, t in opts)
        box_f = "" if is_here else f'<input type="hidden" name="box" value="{e(b)}">'
        fid = f"ash-{k}-" + re.sub(r"[^a-z0-9-]", "", b)
        return (f"<form method='post' action='{base}/me' class='acsh'>{hidden(tok, action='account-share', key=k)}"
                f"{box_f}<label class='sub' for='{fid}'>Subscription</label><select id='{fid}' name='choice'>{sel}"
                f"</select><button class='sm secondary' aria-label='Use this {e(ACCOUNT_LABEL[k])} subscription on "
                f"{e(b)}'>Use</button></form>")

    signed = {(k, m) for k in keys for m, v in peers.items() if v.get("ssh") and (v.get("logins") or {}).get(k)}
    signed |= {(k, here) for k in keys if (logins.get(k) or {}).get("ok")}

    def more(word, name, body):
        return (f"<details class='sdet'><summary class='linkbtn' aria-label='{e(name, quote=True)}'>{e(word)}</summary>"
                f"<div class='sdb'>{body}</div></details>")

    def cell(k, b, is_here, ok, who):
        label = ACCOUNT_LABEL[k]
        td = f"<td data-label='{e(label)}'"
        if ok is None:
            return f"{td} class='mut'><div>Not known yet</div></td>"
        box_f = "" if is_here else f'<input type="hidden" name="box" value="{e(b)}">'
        share = share_form(k, b, is_here) if multi else ""
        if ok:
            name = e(who) if who else "Signed in"
            out_btn = ask(btn, "logout" if is_here else "peer-logout", "Sign out",
                          f"Agents on {e(b)} stop using this {e(label)} account until you sign in again, maybe with a "
                          "different one." + (" Your other machines stay signed in." if multi else ""), k, box_f,
                          go="Sign out", what=f"{label} on {b}")
            return (f"{td}><div><span class='dot ok'></span>{name}"
                    + more("Change", f"Change {label} on {b}", share + out_btn) + "</div></td>")
        verb = btn("login" if is_here else "peer-login", "Sign in", k, extra=box_f, primary=False, small=True,
                   attrs=f" aria-label='Sign in to {label} on {e(b)}'")
        return (f"{td}><div><span class='dot'></span><span class='mut'>Not signed in</span>"
                f"<div style='margin-top:6px'>{verb}</div>"
                + (more("Use another machine's", f"Use another machine's {label} on {b}", share)
                   if share and any(kk == k and m != b for kk, m in signed) else
                   more("Change", f"Change {label} on {b}", share) if share else "") + "</div></td>")

    trs = []
    trs.append(f"<tr><th scope='row'>{e(here)}<div class='sub'>this machine</div></th>" + "".join(
        cell(k, here, True, bool((logins.get(k) or {}).get("ok")), acc_here.get(k, ""))
        for k in keys) + "</tr>")
    for b, v in sorted(peers.items()):
        if not v.get("ssh"):
            trs.append(f"<tr><th scope='row'>{e(b)}</th><td colspan='{len(keys)}' class='mut'>Not connected yet. Your "
                       "machines connect to each other by themselves within a few minutes.</td></tr>")
            continue
        got, acc = v.get("logins") or {}, v.get("accounts") or {}
        trs.append(f"<tr><th scope='row'>{e(b)}</th>" + "".join(
            cell(k, b, False, got.get(k) if k in got else None, acc.get(k, ""))
            for k in keys) + "</tr>")
    foot = []
    if multi:
        foot.append("Your linked machines share each AI subscription by default. Sign in once on any machine. "
                    "For a separate sign-in, choose Its own account before signing in. "
                    "Signing out disconnects only that machine.")
    if (logins.get("antigravity") or {}).get("ok"):
        foot.append("To use Gemini inside T3, turn on Antigravity in T3's Settings, Providers, and sign in there once "
                    "more: T3 keeps its own sign-in.")
    head = "".join(f"<th>{e(ACCOUNT_LABEL[k])}</th>" for k in keys)
    return ("<div class='blk' id='accounts' data-card='accounts'><h2>AI accounts on each machine</h2>"
            "<section class='sec'>" + (slot or NO_SLOT)("accounts")
            + f"<div class='tw'><table class='acct'><thead><tr><th>Machine</th>{head}</tr></thead><tbody>"
            + "".join(trs) + "</tbody></table></div>"
            + (f"<p class='sub' style='margin-bottom:0'>{' '.join(foot)}</p>" if foot else "") + "</section></div>")


def peer_card(res, tok, base):
    """After "Sign in" on another machine (or "Set up the T3 app on your other machines"): one link per machine,
    the code box for sign-ins that show a code to paste back, and a poll that notices when a link is done."""
    e = html.escape
    key = str(res.get("key") or "")
    box = str(res.get("box") or "")
    rows, polls = [], False
    for r in res.get("boxes") or []:
        if not isinstance(r, dict):
            continue
        b = e(str(r.get("box") or "?"))
        if r.get("done"):
            rows.append(f"<li><span class='k'>{b}</span><span class='d'><span class='dot ok'></span>Signed in</span></li>")
        elif r.get("url") and r.get("paste"):
            url = safe_url(r.get("url"), ("https://",))
            rows.append(f"<li data-box='{b}'><span class='k'>{b}</span><span class='d'>1. <a class='btn sm' href='{e(url)}' "
                        "target='_blank' rel='noopener'>Open the sign-in page</a><br>2. Sign in. The page then shows a "
                        "code. Paste it here:"
                        f"<form method='post' action='{base}/me' class='inv' style='margin-top:8px'>"
                        f"{hidden(tok, action='peer-code', key=key, box=str(r.get('box') or ''))}"
                        "<input name='code' autocomplete='off' required placeholder='the code from the sign-in page' "
                        "aria-label='Code from the sign-in page'><button class='sm'>Finish signing in</button></form>"
                        "</span></li>")
        elif r.get("url"):
            polls = True
            url = safe_url(r.get("url"), ("https://",))
            code = (f" and check the code <b class='mono' style='white-space:nowrap'>{e(str(r['code']))}</b>" if r.get("code") else "")
            rows.append(f"<li data-box='{b}'><span class='k'>{b}</span><span class='d'>Open the link, sign in{code}, "
                        f"then approve.</span><span class='a'><a class='btn sm' href='{e(url)}' target='_blank' "
                        f"rel='noopener'>Open the sign-in page for {b}</a></span></li>")
        else:
            rows.append(f"<li><span class='k'>{b}</span><span class='d'><span class='dot warn'></span>"
                        f"{e(str(r.get('error') or 'no answer'))}</span></li>")
    poll = ""
    if polls:
        poll = (f"<script>(function(){{const body=new URLSearchParams({{token:{json.dumps(tok)},action:'peer-check',"
                f"key:{json.dumps(key)},box:{json.dumps(box)},format:'json'}});const t0=Date.now();async function poll(){{"
                "if(Date.now()-t0>15*60*1000)return;try{const r=await fetch('" + base + "/me',{method:'POST',body});"
                "const j=await r.json();if(j.all_done){location.href='" + base + "/me?tab=account#accounts';return}}catch(e){}"
                "setTimeout(poll,4000)}setTimeout(poll,4000)})();</script>")
    what = ACCOUNT_LABEL.get(key) or PEER_LABEL.get(key, key)
    title = f"Sign in to {what} on {e(box)}" if box else f"Set up {e(what)} on your other machines"
    tail = ("This page notices by itself once each machine is done. " if polls else "") + "The links work for 10 minutes."
    return (f"<div class='card' id='peers'><h3>{title}</h3><ul class='rows'>" + "".join(rows)
            + f"</ul><p class='sub'>{tail}</p></div>" + poll)


PROJECT_STATE = {"cloned": ("ok", "copied"), "updated": ("ok", "updated"), "current": ("ok", "up to date"),
                 "skipped": ("warn", "left alone"), "error": ("bad", "failed")}


def skills_section(st, tok, base, btn, slot=None):
    """"Your skills": the person's own GitHub skills repo, linked for every agent in every project on every machine
    (box skills repo, lib/sbskillsrepo.py)."""
    e = html.escape
    sk = st.get("skills_repo")
    if not isinstance(sk, dict):
        return ""
    repo = str(sk.get("repo") or "")
    state = sk.get("state") if isinstance(sk.get("state"), dict) else {}
    lines = []
    if repo and state.get("repo") == repo:
        names = [str(n) for n in state.get("skills") or []]
        if state.get("error"):
            lines.append(f"<p class='err' style='margin:0 0 8px'>{e(str(state['error']))}</p>")
        lines.append(f"<p style='margin:0 0 8px'><span class='dot{' ok' if names and not state.get('error') else ''}'>"
                     f"</span>{len(names)} skill{'' if len(names) == 1 else 's'} from "
                     f"<a href='https://github.com/{e(repo)}'>{e(repo)}</a>"
                     + (f": {e(', '.join(names))}" if names else "") + ".</p>")
        if state.get("conflicts"):
            lines.append("<p class='sub' style='margin:0 0 8px'>Not linked because you already have a skill with that "
                         f"name: {e(', '.join(str(c) for c in state['conflicts']))}. Yours is kept.</p>")
    elif repo:
        lines.append(f"<p class='mut' style='margin:0 0 8px'>Setting up {e(repo)}…</p>")
    off = ask(btn, "skills-repo", "Turn off", "Agents on all your machines stop seeing the skills from this repo. "
              "Skills of your own are kept.", "off", go="Turn off", link=True) if repo else ""
    form = (f"<form method='post' action='{base}/me' class='skrepo'>{hidden(tok, action='skills-repo')}"
            "<label for='sk-repo'>GitHub repo with your skills</label><div class='row'>"
            f"<input id='sk-repo' name='key' required maxlength='200' placeholder='yourname/skills' value='{e(repo)}' "
            "autocomplete='off' spellcheck='false'>"
            f"<button class='sm{' secondary' if repo else ''}'>{'Update' if repo else 'Use these skills'}</button>"
            "</div></form>")
    return (card_head("skills", "Your skills")
            + (slot or NO_SLOT)("skills") + "".join(lines) + form
            + "<div class='sub' style='margin:8px 0 0'>Each folder with a SKILL.md in it becomes a skill for your agents "
            "on all your machines. Changes you push arrive within an hour. " + off + "</div></section></div>")


def projects_section(st, tok, base, slot=None):
    """"Projects on all your machines" (lib/sbprojects.py): git repos in ~ with a remote, each with an on/off button;
    per other machine what the last sync did. Only shown when the person has more than one machine."""
    e = html.escape
    pj = st.get("projects")
    if not isinstance(pj, dict):
        return ""
    slot = slot or NO_SLOT
    head = card_head("projects", "Projects on all your machines")
    if not pj.get("ok"):
        return head + slot("projects") + "<p class='mut' style='margin:0'>Couldn't list your projects just now.</p></section></div>"
    boxes = {str(b): v for b, v in (pj.get("boxes") or {}).items() if isinstance(v, dict)}
    rows = [r for r in pj.get("projects") or [] if isinstance(r, dict) and PROJECT_RE.fullmatch(str(r.get("name") or ""))]
    avail = sorted((r for r in rows if r.get("available")), key=lambda r: (not r.get("everywhere"), r["name"].lower()))
    other = [r for r in rows if not r.get("available")]
    names = sorted(boxes)
    where = (", ".join(names[:-1]) + " and " + names[-1]) if len(names) > 1 else (names[0] if names else "your other machines")

    def box_line(b, v):
        state = str(v.get("state") or "waiting")
        err = str((boxes.get(b) or {}).get("error") or "")
        if state == "waiting":
            if err:  # why is said once, under the list, with the next step
                return f"<span class='pb'><span class='dot warn'></span>{e(b)}: waiting for that machine</span>"
            return f"<span class='pb'><span class='spin' aria-hidden='true'></span>{e(b)}: copying soon</span>"
        cls, label = PROJECT_STATE.get(state, ("", state))
        note = str(v.get("note") or "")
        t3 = "" if state == "error" or v.get("t3") else ". Not in T3 there yet"
        return (f"<span class='pb'><span class='dot {cls}'></span>{e(b)}: {e(label)}"
                + (f" <span class='sub'>{e(note[:200])}</span>" if note else "") + (f"<span class='sub'>{t3}</span>" if t3 else "")
                + "</span>")

    items = []
    for r in avail:
        n = r["name"]
        if r.get("everywhere"):
            d = "".join(box_line(b, v) for b, v in sorted((r.get("boxes") or {}).items()) if isinstance(v, dict)) \
                or "<span class='sub'>On. Copies start within 10 minutes.</span>"
            act = ask(portal_btn(tok, base), "projects", "Stop syncing",
                      f"{e(n)} stops syncing to {e(where)}. The copies already there are kept, but they no longer "
                      "update when you push.", n, '<input type="hidden" name="op" value="off">',
                      go=f"Stop syncing {n}", what=n)
        else:
            d = "<span class='sub'>Only on this machine</span>"
            act = f"<form method='post' action='{base}/me'>{hidden(tok, action='projects', key=n, op='on')}" \
                  f"<button class='secondary sm' aria-label='Sync to all my machines: {e(n)}'>Sync to all my machines</button></form>"
        items.append(f"<li><span class='k mono'>{e(n)}</span><span class='d'>{d}</span><span class='a'>{act}</span></li>")
    out = [head, slot("projects"),
           f"<p class='sub' style='margin-top:0'>Sync a project to {e(where)} so you can work on it there too. Each copy "
           "shows up in T3 on that machine and keeps up with what you push to GitHub. A copy with unsaved changes of its "
           "own is never overwritten.</p>"]
    if items:
        out.append("<ul class='rows prj'>" + "".join(items) + "</ul>")
    elif not other:
        out.append("<p class='mut'>No git projects in your home folder yet.</p>")
    if other:
        out.append("<details class='p' style='margin-top:12px'><summary class='sub' style='cursor:pointer'>"
                   + e(plural(len(other), "project")) + " not on GitHub yet, so they can't be copied</summary><ul class='rows prj'>" + "".join(
                       f"<li><span class='k mono'>{e(r['name'])}</span><span class='d sub'>{e(str(r.get('why') or ''))}</span></li>"
                       for r in other) + "</ul></details>")
    bad = [(b, str(v.get("error"))) for b, v in sorted(boxes.items()) if v.get("error")]
    if bad and any(r.get("everywhere") for r in avail):
        out.append("<p class='sub'>" + " ".join(f"<span class='dot warn'></span><b>{e(b)}</b>: {e(err[:200])}"
                                               for b, err in bad)
                   + " " + owner_link(base, "A machine doesn't copy my projects") + "</p>")
    if any(r.get("everywhere") for r in avail):
        out.append("<p class='sub'>Last synced: " + " · ".join(
            f"{e(b)} {e(ago_text(v['last_sync']) if v.get('last_sync') else 'not yet')}" for b, v in sorted(boxes.items()))
            + ". Copies sync every 30 minutes, and within 10 minutes of a change.</p>")
    return "".join(out) + "</section></div>"


def archive_notice(name, tok, base, slot=None):
    """Projects about to be archived, and archived ones with a Restore button (`box restore`, as this user)."""
    e = html.escape
    u = ((sb.read_json(sb.USAGE, {}) or {}).get("users") or {}).get(name) or {}
    now = time.time()
    pend = pending_archive(name)[:10]
    arch = [str(a.get("name")) for a in (u.get("archives") or []) if isinstance(a, dict)
            and float(a.get("until") or 0) > now and ARCHIVE_RE.fullmatch(str(a.get("name") or ""))][:10]
    out = []
    if pend:
        out.append(f"<p>A project nobody has opened for {e(CFG['PROJECT_TTL_DAYS'])} days moves to the archive, and only "
                   "once all its work is saved on GitHub (or another git server). Nothing is lost: you can bring it "
                   f"back for {e(CFG['ARCHIVE_DAYS'])} days. Keep it if you still use it.</p><ul class='rows'>" + "".join(
                       f"<li><span class='k mono'>{e(p['name'])}</span><span class='d'>Moves to the archive "
                       f"{e(archive_date(p) or 'soon')}</span><span class='a'><form method='post' action='{base}/me'>"
                       f"{hidden(tok, action='project-keep', key=p['name'])}<button class='sm secondary'>Keep it"
                       "</button></form></span></li>" for p in pend) + "</ul>")
    if arch:
        out.append("<div class='p'>In the archive (you can bring these back for " + e(CFG["ARCHIVE_DAYS"]) + " days): " + ", ".join(
            f"<b>{e(a)}</b> <form method='post' action='{base}/me' style='display:inline'>"
            f"{hidden(tok, action='restore', key=a)}<button class='linkbtn'>Bring back {e(a)}</button></form>" for a in arch)
            + "</div>")
    slot = slot or NO_SLOT
    if not out and slot.card != "archive":
        return ""
    return (card_head("archive", "Archive")
            + slot("archive") + ("".join(out) or "<p class='mut'>Nothing archived right now.</p>") + "</section></div>")


def connect_section(name):
    """More options > Terminal access: a prompt for the agent on their own computer (Claude Code, Codex, ...),
    copied with one button. The same text is at /_box/connect.md."""
    e = html.escape
    ssh_host = core.live_ssh_host()
    if not ssh_host:
        return ""  # not switched on for this machine yet: show nothing rather than a dead end
    text = sbconnect.connect_text(name, PUBLIC, ssh_host)
    return f"""<p>Reach this machine from your laptop's terminal. Paste this into the AI agent on your laptop.</p>
<div class="line"><button type="button" class="sm secondary" id="connect-copy" data-copy="connect-prompt">Copy terminal prompt</button></div>
<textarea id="connect-prompt" readonly hidden>{e(text)}</textarea>
<p class="sub">Same text: <a href="/_box/connect.md">{e(PUBLIC)}/_box/connect.md</a></p>"""
