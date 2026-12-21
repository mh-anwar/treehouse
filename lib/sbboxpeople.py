"""Friends, invites, group servers and shared skills: requests root acts on."""

import json
import os
import re
import sys
import time

import sbcommon as sb
from sbboxcore import CFG, HOME, ME, fmt_ts, is_friend
from sbboxask import admin_request, provisioner_trouble, shared_request
from sbboxagents import request_line


def cmd_invite(a):
    """Ask root for a one-time invite link. Only accounts in ADMIN_USERS get an answer."""
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("only the owner's accounts can invite people. "
                 "Ask the owner, or `box request \"invite <name>\"`.")
    rid = f"{os.getpid()}{int(time.time() * 1000)}{os.urandom(4).hex()}"
    req = {"action": "invite", "note": (a.note or "")[:120], "days": a.days, "tailscale": a.tailscale,
           "create": not a.no_create}
    if a.username:
        if a.no_create:
            sys.exit("--username needs the account to be created now; drop --no-create")
        req["username"] = a.username.strip()[:32]
    if a.email:
        req["email"] = a.email.strip()[:254]
    elif sb.public_mode(CFG) == "cloudflare" and not a.tailscale:
        sys.exit("this machine uses Cloudflare Access: give the friend's email, e.g. "
                 "box invite --email sam@example.com --note \"Sam\" (they log in with it)")
    path = os.path.join(sb.ADMIN_DROP, f"{rid}.json")
    tmp = os.path.join(sb.ADMIN_DROP, f".{rid}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(req, f)
        os.rename(tmp, path)  # the path unit only reacts to *.json, so it never sees a half-written file
    except OSError as e:
        sys.exit(provisioner_trouble(f"the machine couldn't take this request ({e.strerror or e})"))
    reply = os.path.join(sb.ADMIN_REPLIES, f"{rid}.json")
    # creating the account (and, in cloudflare mode, updating the Access allow list) takes a while
    wait = 30 if a.no_create and not a.email else 120
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            with open(reply) as f:
                res = json.load(f)
            break
        except (FileNotFoundError, ValueError):
            time.sleep(0.25)
    else:
        sys.exit(provisioner_trouble(f"the machine didn't answer within {wait} seconds"))
    if a.json:
        print(json.dumps(res))
        return
    if not res.get("ok"):
        sys.exit(res.get("error", "invite failed"))
    print(res["message"])
    if res.get("username"):
        what = (f"login link {res['id']} works once until "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(res['expires']))}; " if res.get("id") else "")
        print(f"\n(account {res['username']} created; {what}undo: box friends remove {res['username']})",
              file=sys.stderr)
    elif res.get("id"):
        exp = time.strftime("%Y-%m-%d %H:%M", time.localtime(res["expires"]))
        print(f"\n(invite {res['id']}, single use, expires {exp})", file=sys.stderr)
    elif res.get("note"):
        print(f"\n({res['note']})", file=sys.stderr)


# ---------- friends (box owner/admins, no sudo): root acts on admin-drop requests ----------

FRIENDS_USAGE = """usage: box friends [--json]                      list friends
       box friends remove NAME [--archive]       delete the account (--archive: keep a tarball of the home first)
       box friends suspend NAME | resume NAME    lock out / let back in (files kept)
       box friends email NAME EMAIL              link an email to NAME and let it through Cloudflare Access
       box friends access                        the exact Cloudflare allow list + seats in use
       box friends requests [--all]              what friends asked for with `box request` (--all: closed too)
       box friends requests approve|done|decline ID [--why TEXT]
                                                 approve = install it (even one on the never-install list); done = handled it
       box friends issues [--days N]             what everyone's agents logged with `box issue`
       box friends relink NAME [MACHINE]         link NAME's T3 with their other machines now (only their T3 links)
       box friends boxes ["NAME=IP NAME=IP"]     your treehouse boxes for the dashboard's Boxes card (same line
                                                 on every machine; Tailscale IPs; "" clears it)"""


def friends_ago(ts):
    if not ts:
        return "-"
    d = max(0, time.time() - float(ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def cmd_friends(a):
    """Owner self-serve: list/remove/suspend friends, link emails, requests, issues. Root does the work;
    only ADMIN_USERS accounts get an answer (the drop file's owner is the identity)."""
    def fail(msg):
        if a.json:
            print(json.dumps({"ok": False, "error": msg}))
            sys.exit(1)
        sys.exit(f"box friends: {msg}")

    if ME.pw_name not in sb.admin_users(CFG):
        fail("only the owner's accounts can manage friends. Ask the owner.")
    act, args = a.action or "list", list(a.args or [])
    need = {"remove": 1, "suspend": 1, "resume": 1, "email": 2}
    if act == "relink" and len(args) not in (1, 2):
        fail(FRIENDS_USAGE)
    if act == "invites":  # unused invite links; `box friends invites cancel ID` stops one working
        if args and (args[0] != "cancel" or len(args) != 2):
            fail("usage: box friends invites [cancel ID]")
    if act in need and len(args) != need[act]:
        fail(FRIENDS_USAGE)
    if act == "requests" and args and (args[0] not in ("approve", "done", "decline") or len(args) != 2):
        fail(FRIENDS_USAGE)
    if act in ("list", "access", "issues", "update") and args or act == "boxes" and len(args) > 1:
        fail(FRIENDS_USAGE)
    if act == "boxes" and not args:  # the conf is world-readable: no need to ask root
        cur = sb.boxes(CFG)
        if a.json:
            print(json.dumps({"ok": True, "boxes": cur}))
        else:
            print(" ".join(f"{n}={ip}" for n, ip in cur.items()) or 'no other machines. add them: box friends boxes '
                  '"thisbox=100.x.y.z otherbox=100.x.y.z"')
        return
    req, wait = {"action": "friends-" + act}, 60
    if act in ("remove", "suspend", "resume"):
        req["name"] = args[0]
        wait = 900 if a.archive else 180
        if a.archive:
            req["archive"] = True
    elif act == "email":
        req.update(name=args[0], email=args[1])
    elif act == "requests" and args:
        req = {"action": "friends-request", "op": args[0], "id": args[1], "reason": (a.why or "")[:200]}
    elif act == "requests":
        req["all"] = a.all
    elif act == "issues":
        req["days"] = a.days
    elif act == "boxes":
        req["boxes"] = args[0]
    elif act == "relink":
        req.update(name=args[0], box=args[1] if len(args) > 1 else "")
        wait = 660
    elif act == "invites" and args:
        req = {"action": "friends-invite-cancel", "id": args[1]}
    res = admin_request(req, wait)
    if not isinstance(res, dict):
        fail("bad answer from the machine")
    if a.json:
        print(json.dumps(res))
        sys.exit(0 if res.get("ok") else 1)
    if not res.get("ok"):
        fail(res.get("error") or "failed")
    P = sb.printable
    for w in res.get("warnings") or []:
        print(f"warning: {P(w)}", file=sys.stderr)
    if act == "list":
        rows = res.get("friends") or []
        if not rows:
            print("no friends yet. invite one: box invite --email THEIR-EMAIL --note \"who\"")
        else:
            print(f"{'USERNAME':<16}{'STATUS':<11}{'JOINED':<12}{'DISK':>8}  {'LAST ACTIVE':<12} EMAIL")
        for r in rows:
            joined = time.strftime("%Y-%m-%d", time.localtime(r["joined"])) if r.get("joined") else "?"
            disk = sb.size_text(r["disk"]) if r.get("disk") is not None else "-"
            over = " (over budget)" if r.get("over_budget") else ""
            print(f"{P(r['username']):<16}{P(r['status']):<11}{joined:<12}{disk:>8}  "
                  f"{friends_ago(r.get('last_active')) if r.get('last_active') else 'not this week':<12} "
                  f"{P(r.get('email') or '-')}{over}")
        if res.get("open_requests"):
            print(f"\n{res['open_requests']} open request(s): box friends requests")
    elif act == "access":
        for r in res.get("emails") or []:
            print(f"{P(r['email']):<40} {P(r['who'])}")
        print(f"\n{res.get('used')} of {res.get('limit')} sign-in seats in use. "
              "Link one to a friend: box friends email NAME EMAIL")
    elif act == "invites" and not args:
        inv = res.get("invites") or []
        if not inv:
            print("No unused invite links.")
        for r in inv:
            print(f"{P(r['id'])}  {P(r.get('email') or 'anyone with the link'):<32} works until "
                  f"{fmt_ts(r['expires']) if r.get('expires') else '?'}")
        if inv:
            print("\nCancel one: box friends invites cancel ID")
    elif act == "requests" and not args:
        reqs = res.get("requests") or []
        if not reqs:
            print("no open requests")
        for r in reqs:
            print(f"{P(r['id'])}  {friends_ago(r['ts'])}  {P(r['user'])}: {request_line(r).split('  ', 1)[1]}")
        if reqs:
            print("\nanswer: box friends requests approve ID (installs a package request) | done ID (it's handled) "
                  "| decline ID [--why TEXT]")
    elif act == "issues":
        groups = res.get("groups") or []
        if not groups:
            print(f"no agent-reported issues in the last {res.get('days')} days")
        else:
            print(f"{res.get('total')} issue(s) from {res.get('users')} user(s), {len(groups)} distinct, "
                  f"last {res.get('days')} days (most widespread first):\n")
        for g in groups:
            print(f"{g['count']:>3}x [{g['kind']}]{' auto' if g.get('auto') else ''} {P(g['text'])}\n"
                  f"      {', '.join(map(P, g['users']))} · last {friends_ago(g['last'])} · {P(g['agent'])}")
    else:
        print(P(res.get("message") or "done"))


# ---------- shared servers (the whole group owns them; root acts on requests) ----------

def cmd_shared(a):
    def done(res):
        if a.json:
            print(json.dumps(res))
            sys.exit(0 if res.get("ok") else 1)
        if not res.get("ok"):
            sys.exit(f"box shared {a.action}: {res.get('error', 'failed')}")
        if "lines" in res:
            print("\n".join(res["lines"]) or "(no log lines yet)")
        elif "servers" not in res:
            print(res.get("message", "done"))
        sys.exit(0)

    import sbshared
    err = sbshared.parse_tail(a)
    if err:
        done({"ok": False, "error": err})
    if a.action == "ls":
        servers = sbshared.list_servers(CFG)
        if not a.json:
            if not servers:
                print("no shared servers yet. make one: box shared create NAME --desc \"what it does\"")
            for x in servers:
                print(f"{x['name']:<20} {x['state']:<10} port {x['port'] or '-':<6} "
                      f"{sb.printable(' '.join(x['cmd'])) or '(nothing set to run)'}\n"
                      f"{'':<20} {sb.printable(x.get('desc') or '') or '(no description yet: box shared describe ' + x['name'] + ' TEXT)'}\n"
                      f"{'':<20} {x['dir']}  by {x['created_by']}, last change {x['updated_by']} "
                      f"{fmt_ts(x['updated']) if x.get('updated') else ''}")
        done({"ok": True, "servers": servers})
    if ME.pw_name not in sb.admin_users(CFG) and not is_friend():
        done({"ok": False, "error": "only friends and the owner's accounts can manage shared servers"})
    if not a.name:
        done({"ok": False, "error": f"usage: box shared {a.action} NAME"})
    if not sbshared.NAME_RE.match(a.name):
        done({"ok": False, "error": "name: 2-31 lowercase letters, digits or -, starting with a letter"})
    req = {"action": a.action, "name": a.name}
    if a.action == "create":
        if not getattr(a, "desc", None) or a.cmd:
            done({"ok": False, "error": "usage: box shared create NAME --desc \"what it does and who it's for\""})
        req["desc"] = a.desc
    elif a.action == "describe":
        if "--json" in (a.cmd or []):  # typed after the text: an option, not part of the description
            a.json = True
        text = " ".join(w for w in a.cmd or [] if w != "--json") or getattr(a, "desc", None)
        if not text:
            done({"ok": False, "error": "usage: box shared describe NAME \"what it does and who it's for\""})
        req["desc"] = text
        a.cmd = None
    if a.action == "set":
        if not a.cmd:
            done({"ok": False, "error": "usage: box shared set NAME [--port P] -- COMMAND..."})
        req.update(cmd=a.cmd, port=a.port)
    elif a.action not in ("create", "describe") and (a.cmd or a.port is not None):
        done({"ok": False, "error": f"box shared {a.action} takes only a NAME"})
    if a.action == "logs":
        req["lines"] = a.lines
    done(shared_request(req))


# ---------- shared skills (a catalog; nothing is installed until the owner says so) ----------

SKILL_LINK_DIRS = [".claude/skills", ".agents/skills"]  # Claude Code + opencode, Codex + opencode


def skill_catalog():
    """name -> {"path", "description", "source"}; admin-shared skills override the built-in ones."""
    out = {}
    for src, root in (("built-in", sb.SKILLS_BUILTIN), ("shared", sb.SKILLS_SHARED)):
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for n in names:
            d = os.path.join(root, n)
            md = os.path.join(d, "SKILL.md")
            if not re.match(sb.SKILL_NAME_RE, n) or not os.path.isfile(md):
                continue
            desc = ""
            try:
                with open(md) as f:
                    head = f.read(4096)
                m = re.search(r"^description:\s*(?:>-?\s*\n)?(.+?)(?:\n\S|\n---)", head, re.M | re.S)
                desc = " ".join(m.group(1).split()) if m else ""
            except OSError:
                pass
            by = (sb.read_json(os.path.join(d, ".sharedbox.json"), {}) or {}).get("by")
            out[n] = {"path": d, "description": desc, "source": f"shared by {by}" if by else src}
    return out


def skill_state(name, path):
    """'installed', 'yours' (a skill of your own with that name), or ''."""
    states = set()
    for rel in SKILL_LINK_DIRS:
        p = os.path.join(HOME, rel, name)
        if os.path.islink(p):
            states.add("installed" if os.path.realpath(p) == os.path.realpath(path) else "yours")
        elif os.path.exists(p):
            states.add("yours")
    return "yours" if "yours" in states else ("installed" if states else "")


def need_skill(cat, name):
    if name not in cat:
        sys.exit(f"no shared skill called {name!r}. See `box skills`.")
    return cat[name]


def cmd_skills(a):
    cat = skill_catalog()
    if a.action == "ls":
        if a.json:
            print(json.dumps({n: dict(v, state=skill_state(n, v["path"])) for n, v in cat.items()}))
            return
        if not cat:
            print("no shared skills on this machine yet")
            return
        for n, v in cat.items():
            st = skill_state(n, v["path"])
            mark = {"installed": "[installed] ", "yours": "[you have your own] "}.get(st, "")
            print(f"{n:22} {mark}{v['description'][:100]}  ({v['source']})")
        print("\nMore about each: box skills show NAME. Agents: ask your user before `box skills add NAME`.")
    elif a.action == "show":
        v = need_skill(cat, a.name)
        print(f"# {v['path']}\n")
        with open(os.path.join(v["path"], "SKILL.md")) as f:
            print(f.read())
        extra = [os.path.relpath(os.path.join(r, fn), v["path"]) for r, _, fs in os.walk(v["path"]) for fn in fs
                 if fn not in ("SKILL.md", ".sharedbox.json")]
        if extra:
            print("other files: " + ", ".join(sorted(extra)))
    elif a.action == "add":
        v = need_skill(cat, a.name)
        todo = []
        for rel in SKILL_LINK_DIRS:  # check every location before touching any, so nothing is half-installed
            p = os.path.join(HOME, rel, a.name)
            if os.path.islink(p) and os.path.realpath(p) == os.path.realpath(v["path"]):
                continue
            if os.path.lexists(p):
                sys.exit(f"~/{rel}/{a.name} already exists and isn't the shared one; "
                         "rename or remove yours first (box never overwrites your own skills)")
            todo.append(p)
        for p in todo:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            os.symlink(v["path"], p)
        print(f"installed {a.name} for Claude Code, Codex and opencode (new agent sessions pick it up)")
    elif a.action == "rm":
        removed = 0
        roots = [os.path.realpath(r) for r in (sb.SKILLS_BUILTIN, sb.SKILLS_SHARED)]
        for rel in SKILL_LINK_DIRS:
            p = os.path.join(HOME, rel, a.name)
            if os.path.islink(p) and os.path.dirname(os.path.realpath(p)) in roots:
                os.unlink(p)
                removed += 1
        print(f"removed {a.name}" if removed else f"{a.name} isn't installed from the catalog (your own skills are left alone)")
    elif a.action in ("share", "unshare"):
        if ME.pw_name not in sb.admin_users(CFG):
            sys.exit("only the owner's accounts can publish skills. Ask the owner, "
                     "or `box request \"share skill <name>\"`.")
        if a.action == "unshare":
            res = admin_request({"action": "unshare-skill", "name": a.name}, 30)
        else:
            res = admin_request(pack_skill(a.name), 30)
        if not res.get("ok"):
            sys.exit(res.get("error", "failed"))
        print(res.get("message", "done"))


def pack_skill(src):
    """A skill directory as a JSON request (text files only, size-capped)."""
    src = os.path.abspath(os.path.expanduser(src or ""))
    name = os.path.basename(src.rstrip("/"))
    if not re.match(sb.SKILL_NAME_RE, name):
        sys.exit(f"skill directory name {name!r} must be lowercase letters, digits and dashes")
    if not os.path.isfile(os.path.join(src, "SKILL.md")):
        sys.exit(f"{src} has no SKILL.md")
    files, total = {}, 0
    for root, dirs, fns in os.walk(src):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in fns:
            if fn.startswith("."):
                continue
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, src)
            if os.path.islink(p) or not os.path.isfile(p):
                sys.exit(f"{rel}: only regular files can be shared (no symlinks)")
            try:
                with open(p, encoding="utf-8") as f:
                    text = f.read()
            except UnicodeDecodeError:
                sys.exit(f"{rel}: only text files can be shared")
            total += len(text.encode())
            files[rel] = {"text": text, "exec": bool(os.stat(p).st_mode & 0o111)}
    if len(files) > sb.SKILL_MAX_FILES or total > sb.SKILL_MAX_BYTES:
        sys.exit(f"too big to share: {len(files)} files, {total} bytes "
                 f"(limit {sb.SKILL_MAX_FILES} files, {sb.SKILL_MAX_BYTES} bytes)")
    return {"action": "share-skill", "name": name, "files": files}
