"""The dashboard's buttons as commands: `box _portal` (run as the user by sharedbox-admin) and `box login`."""

import functools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import sbcommon as sb
import sbconnect
import sbrunning
from sbboxcore import (
    BOX, CFG, FED_STATE, HOME, ME, UNIT_DIR, emit, fed_peers, fed_send_json, me_box, projects_peers, read_secret,
    sctl, user_env)
from sbboxask import issues_on, set_issues, shared_request
from sbboxagents import PORTAL_LOGINS, git_ident
from sbboxserve import (
    PORTAL_SERVER_OPS, janitor_keep, janitor_stop, janitor_view, list_services, portal_own_server,
    portal_project_keep, portal_running_ok, portal_running_stop, portal_server_meta, portal_server_name,
    portal_unit_port, running_ok_keys, serve_meta, server_lock, ServerBusy, note_applied, _rewrite_meta, _serve_op)
from sbboxt3 import (
    is_t3_owner, phone_hours, portal_t3, t3_app_fleet, t3_app_here, t3_app_paired, t3_env, t3_live_env, t3_ports,
    t3_running_version, t3_up)
from sbboxchat import t3_chat
from sbboxskills import (
    skills_repo_conf, skills_repo_hook_msg, skills_repo_nudge, skills_repo_paths, skills_repo_push, skills_repo_set,
    skills_repo_sync)
from sbboxaccounts import (
    claude_use_machines,
    ACCOUNT_FILES, ACCOUNT_KEYS, ACCOUNT_LABELS, ACCOUNT_MAX, GROUP_RE, account_group, account_groups,
    account_push, account_put, account_share, accounts_info, claude_own, claude_push, codex_changed, codex_observe,
    codex_pass, codex_promise, codex_start,
    claude_token_info, gh_finish, login_account, mark_setup_done, portal_logged_in, portal_login_code,
    portal_login_start, portal_login_wait, portal_logout, set_account_group, set_claude_group,
    sign_in_state, t3_json)
from sbboxfed import PEER_LOGINS, link_label, portal_peer_code, portal_peer_login, portal_peer_logout, t3_env_id, t3_links_view
from sbboxcrash import crash_list
from sbboxproblems import PORTAL_PROBLEMS


def portal_status():
    out = {"logins": {}, "t3": None}
    for key, (label, cmd, _) in PORTAL_LOGINS.items():
        if shutil.which(cmd[0]):
            out["logins"][key] = {"label": label, "ok": portal_logged_in(key)}
            if out["logins"][key]["ok"]:
                mark_setup_done(key)  # also covers friends who logged in before setup-done was written here
    if out["logins"].get("gh", {}).get("ok") and not all(git_ident()):
        gh_finish()
    r, host = t3_ports(), sb.tailscale_ip4()
    if r and host and shutil.which("t3"):
        _, _, env = t3_env()
        out["t3"] = {"url": f"http://{host}:{r[0]}/", "running": t3_up(host, env)}
        out["t3"]["app"] = t3_app_paired()  # the start card leads with "Open T3" once the app has connected
        mine = ((sb.read_json(sb.T3_STATE, {}) or {}).get("accounts") or {}).get(ME.pw_name) or {}
        out["t3"]["state"] = str(mine.get("state") or "") if isinstance(mine, dict) else ""  # root's last tick
        out["t3"]["version"] = t3_running_version() or (str(mine.get("version") or "") if isinstance(mine, dict)
                                                         else "")
        out["t3_port"] = r[0]
        out["t3_id"] = t3_env_id()  # the federation pass spots machines copied from one another (fed_link_t3)
    name, email = git_ident()
    out["git"] = {"name": name, "email": email}
    out["ssh"] = bool(ssh_keys())
    # this person's other boxes and which logins are done there (from the last federation pass / approvals)
    st = sb.read_json(FED_STATE, {}) or {}
    out["accounts"] = {k: login_account(k) for k in ACCOUNT_KEYS if (out["logins"].get(k) or {}).get("ok")}
    out["account_groups"] = {k: account_group(k) for k in ACCOUNT_FILES}
    out["claude_group"] = out["account_groups"]["claude"]
    out["claude_own"] = bool(out["claude_group"])

    def peer_groups(p, v):  # an older machine says only whether Claude is its own; the others were never shared
        g = dict(v.get("account_groups") or {}) if isinstance(v.get("account_groups"), dict) else {}
        g.setdefault("claude", v["claude_group"] if isinstance(v.get("claude_group"), str) else
                     (p if v.get("claude_own") else ""))
        for k in ACCOUNT_FILES:
            g.setdefault(k, p)
        return {k: str(x) for k, x in g.items() if k in ACCOUNT_FILES}
    out["boxes"] = {p: {"ssh": bool(v.get("ssh")), "logins": dict(v.get("logins") or {}),
                        "accounts": dict(v.get("accounts") or {}), "claude_own": bool(v.get("claude_own")),
                        "account_groups": peer_groups(p, v)}
                    for p, v in (st.get("peers") or {}).items() if isinstance(v, dict)}
    sk = skills_repo_conf()  # the Account tab's "Your skills"
    out["skills_repo"] = {"repo": sk["repo"], "state": sb.read_json(skills_repo_paths()[2], {}) or {}}
    out["boxes_checked"] = int(st.get("ts") or 0)
    out["box"] = st.get("self") or socket.gethostname().split(".")[0]
    out["running_ok"] = running_ok_keys()
    out["t3_links"] = t3_links_view()  # the Machines tab: T3 links to other machines that keep failing
    out["issues_on"] = issues_on()
    out["sweep"] = janitor_view()  # the Servers tab's Cleanup card (lib/sbsweep.py findings for this account)
    if len(sb.boxes(CFG)) > 1:  # the Account tab's "Projects on all your machines" (lib/sbprojects.py)
        try:
            import sbprojects
            out["projects"] = sbprojects.summary(HOME, projects_peers())
        except Exception as ex:  # noqa: BLE001 - the rest of the dashboard must still load
            out["projects"] = {"ok": False, "error": str(ex)[:200]}
    return out


def portal_team(req):
    """Teammates' agents in a T3 (the dashboard's "Let a teammate's agents work in your T3"). Root calls this as
    each side: op "grant" as the T3's owner (a one-time pairing link labelled for the teammate), "accept" as the
    teammate (link it, at the access level the owner chose), "list" and "revoke" as the owner, "forget" as the
    teammate. See sbconnect.team_*."""
    op = req.get("op")
    if not shutil.which("t3"):
        return {"ok": False, "error": "T3 isn't installed on this machine yet. Ask the owner."}
    if op == "list":
        sessions = t3_json(["auth", "session", "list"])
        return {"ok": True, "grants": sbconnect.team_grants(sessions or [])}
    if op == "grant":
        to = str(req.get("to") or "")
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", to) or to == ME.pw_name:
            return {"ok": False, "error": "pick a teammate"}
        res = portal_t3(True, label=sbconnect.team_label(to), ttl="10m")
        return {"ok": True, "pair_url": res["pair_url"]} if res.get("ok") else res
    if op == "accept":
        origin, code = sbconnect.split_pair_url(str(req.get("pair_url") or ""))
        access = req.get("access")
        if not origin or access not in sbconnect.TEAM_ACCESS:
            return {"ok": False, "error": "bad request"}
        up = portal_t3(False)  # make sure this account's T3 runs: the link is saved by the running T3
        if not up.get("ok"):
            return up
        host, port, env = t3_env()
        deadline = time.time() + 150
        while not t3_up(host, env):
            if time.time() > deadline:
                return {"ok": False, "error": "their T3 is still starting; try again in a minute"}
            time.sleep(2)
        for old in sbconnect.team_links_to(t3_json(["environment", "list"]) or [], origin):  # a renewal replaces
            subprocess.run(["t3", "environment", "unlink", old], env=dict(user_env(), **t3_live_env(host, env)),
                           capture_output=True, timeout=60)
        r = subprocess.run(["t3", "environment", "link", origin, "--pairing-code", code, "--access", access],
                           env=dict(user_env(), **t3_live_env(host, env)), capture_output=True, text=True,
                           errors="replace", timeout=90)
        if r.returncode != 0:
            return {"ok": False, "error": "linking failed: " + ((r.stderr or r.stdout).strip().splitlines() or ["?"])[-1][:200]}
        return {"ok": True}
    if op == "revoke":
        sessions = t3_json(["auth", "session", "list"]) or []
        to = str(req.get("to") or "")
        ids = [g["session"] for g in sbconnect.team_grants(sessions) if g["to"] == to]
        host, port, env = t3_env()
        for sid in ids:
            subprocess.run(["t3", "auth", "session", "revoke", sid], env=dict(user_env(), **t3_live_env(host, env)),
                           capture_output=True, timeout=60)
        return {"ok": True, "revoked": len(ids), "origin": f"http://{host}:{port}"}
    if op == "forget":
        origin = str(req.get("origin") or "")
        host, port, env = t3_env()
        for old in sbconnect.team_links_to(t3_json(["environment", "list"]) or [], origin):
            subprocess.run(["t3", "environment", "unlink", old], env=dict(user_env(), **t3_live_env(host, env)),
                           capture_output=True, timeout=60)
        return {"ok": True}
    return {"ok": False, "error": "unknown action"}


def ssh_keys():
    try:
        with open(os.path.join(HOME, ".ssh", "authorized_keys")) as f:
            return [l.strip() for l in f if l.strip() and not l.startswith("#")]
    except OSError:
        return []


def portal_add_key(key):
    key, err = sb.validate_pubkey(key)
    if err:
        return {"ok": False, "error": err}
    keys = ssh_keys()
    if key.split()[:2] not in [k.split()[:2] for k in keys]:
        os.makedirs(os.path.join(HOME, ".ssh"), mode=0o700, exist_ok=True)
        path = os.path.join(HOME, ".ssh", "authorized_keys")
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w") as f:
            f.write(key + "\n")
    return {"ok": True, "key_added": True}


PORTAL_LOG_LINES = 100
PORTAL_LOG_BYTES = 48 * 1024


def portal_cap_lines(lines):
    """The last PORTAL_LOG_LINES lines, at most PORTAL_LOG_BYTES in total, as printable text."""
    out, size = [], 0
    for l in reversed([str(x) for x in lines][-PORTAL_LOG_LINES:]):
        l = l[:2000]
        size += len(l) + 1
        if size > PORTAL_LOG_BYTES:
            break
        out.append(l)
    return out[::-1]


def portal_serve_ls():
    seen, servers = set(), []
    for s in list_services():
        if s["name"] != "t3" and portal_server_name(s["name"]):
            seen.add(s["name"])
            servers.append({"name": s["name"], "state": s["state"], "port": portal_unit_port(s["name"]),
                            **portal_server_meta(s["name"])})
    try:  # a stopped, unloaded unit still has its file
        files = sorted(os.listdir(UNIT_DIR))
    except OSError:
        files = []
    for fn in files:
        n = fn[3:-8] if fn.startswith("sb-") and fn.endswith(".service") else ""
        if n and n != "t3" and n not in seen and portal_server_name(n):
            servers.append({"name": n, "state": "stopped", "port": portal_unit_port(n), **portal_server_meta(n)})
    return {"ok": True, "servers": sorted(servers, key=lambda s: s["name"])}


def server_change(fn):
    """A dashboard action that changes one of this account's servers: what it reads and what it writes are one step."""
    @functools.wraps(fn)
    def change(name, *rest):
        own = portal_own_server(name)
        if not own:
            return {"ok": False, "error": "No such server. Refresh the page."}
        try:
            with server_lock(f"sb-{own}.service"):
                return fn(own, *rest)
        except ServerBusy as ex:
            return {"ok": False, "error": str(ex)}
    return change


@server_change
def portal_serve_set(name, what, value):
    """The dashboard's per-server switches: keep running (on|off), pause during hackathons (pause|keep)."""
    name = portal_own_server(name)
    if not name:
        return {"ok": False, "error": "No such server. Refresh the page."}
    meta = serve_meta(name)
    if what == "keep" and value in ("on", "off"):
        meta["keep"] = value == "on"
        if meta["keep"]:
            meta["importance"], meta["hackathon"] = "important", ""
        msg = (f"{name} is marked keep running. Nothing on this machine stops it by itself, and it restarts if it "
               "ever stops." if meta["keep"] else f"{name} is no longer marked keep running.")
    elif what == "hackathon" and value in ("pause", "keep"):
        if value == "pause" and meta.get("keep"):
            return {"ok": False, "error": f"{name} is marked keep running, so hackathon mode never pauses it."}
        meta["hackathon"] = "pause" if value == "pause" else ""
        msg = (f"{name} will be stopped while hackathon mode is on and started again when it ends." if value == "pause"
               else f"{name} keeps running during hackathons.")
    else:
        return {"ok": False, "error": "unknown action"}
    _rewrite_meta(name, meta)
    return {"ok": True, "name": name, "message": msg}


@server_change
def portal_serve_describe(name, req):
    """What a server is for, from the dashboard: the same check and record as `box serve describe`."""
    import sbshared
    name = portal_own_server(name)
    if not name:
        return {"ok": False, "error": "No such server. Refresh the page."}
    about, err = sbshared.check_desc(req.get("about"))
    if err:
        return {"ok": False, "error": err[:1].upper() + err[1:] + "."}
    meta = serve_meta(name)
    meta["about"] = about
    if req.get("importance") in ("important", "safe-to-stop") and not meta.get("keep"):
        meta["importance"] = req["importance"]
    _rewrite_meta(name, meta)
    return {"ok": True, "name": name, "message": f"Saved. {name}: {about}"}


def portal_shared_describe(name, text):
    name = portal_server_name(name)
    if not name:
        return {"ok": False, "error": "no such server"}
    text = " ".join(str(text or "").split())
    if not text or text.startswith("-"):
        return {"ok": False, "error": "Write one plain sentence saying what it does and who it's for."}
    out = portal_shared(["describe", name, text], {"ok": False, "error": "group servers aren't set up on this machine yet"})
    if out.get("ok"):
        out["message"] = f"Saved. Everyone now sees what {name} is for."
    return dict(out, name=name)


@server_change
def portal_serve_ctl(name, op):
    name = portal_own_server(name)
    if not name or op not in PORTAL_SERVER_OPS + ("rm",):
        return {"ok": False, "error": "no such server"}
    if op == "rm":  # the dashboard's Remove: same as `box serve rm NAME` (the unit goes, the files stay)
        u = f"sb-{name}.service"
        sctl("disable", "--now", u, capture=True)
        try:
            os.unlink(os.path.join(UNIT_DIR, u))
        except FileNotFoundError:
            pass
        note_applied(u, None)
        sctl("daemon-reload", capture=True)
        return {"ok": True, "name": name, "op": op, "state": "removed", "message": f"{name}: removed"}
    r = _serve_op(op, f"sb-{name}.service")
    if r.returncode != 0:
        return {"ok": False, "error": f"{op} {name} failed: " + (r.stderr or r.stdout or "").strip()[-300:]}
    state = next((s["state"] for s in list_services() if s["name"] == name), "stopped")
    return {"ok": True, "name": name, "op": op, "state": state,
            "message": f"{name}: {'stopped' if op == 'stop' else op + 'ed'}"}


def portal_serve_logs(name):
    name = portal_own_server(name)
    if not name:
        return {"ok": False, "error": "no such server"}
    r = subprocess.run(["journalctl", "--user", "-u", f"sb-{name}.service", "-n", str(PORTAL_LOG_LINES),
                        "--no-pager", "-o", "short-iso"], env=user_env(), capture_output=True,
                       text=True, errors="replace", timeout=30)
    return {"ok": True, "name": name, "lines": portal_cap_lines(r.stdout.splitlines())}


def portal_running():
    """The dashboard's Running card: what runs for this account, no container ids."""
    keep = ("key", "kind", "name", "detail", "mem", "age", "pids", "stop", "cpu_usec", "about", "keep", "exec",
            "importance")
    return [{k: it.get(k) for k in keep if k in it} for it in sbrunning.with_meta(sbrunning.running(ME.pw_uid, HOME), HOME)]


def portal_shared(args, missing):
    """Run `box shared ARGS --json` (a fresh process, as this user) and pass its JSON answer through.
    `missing` is the answer when this machine's `box` has no `shared` command yet."""
    r = subprocess.run([sys.executable, "-I", BOX, "shared", *args, "--json"],
                       capture_output=True, text=True, errors="replace", timeout=240)
    for line in reversed(r.stdout.splitlines()):
        try:
            out = json.loads(line)
        except ValueError:
            continue
        if isinstance(out, dict):
            if isinstance(out.get("lines"), list):
                out["lines"] = portal_cap_lines(out["lines"])
            return out
    if r.returncode == 2 and "invalid choice" in r.stderr:
        return missing
    return {"ok": False, "error": "group servers: " + ((r.stderr or "").strip()[-300:] or "no answer")}


def portal_shared_ls():
    out = portal_shared(["ls"], {"ok": True, "servers": [], "unavailable": True})
    if out.get("ok") and not isinstance(out.get("servers"), list):
        out["servers"] = []
    return out


def portal_shared_ctl(name, op):
    name = portal_server_name(name)
    if not name or op not in PORTAL_SERVER_OPS:
        return {"ok": False, "error": "no such server"}
    return dict(portal_shared([op, name], {"ok": False, "unavailable": True,
                                           "error": "group servers aren't set up on this machine yet"}),
                name=name, op=op)


def portal_shared_logs(name):
    name = portal_server_name(name)
    if not name:
        return {"ok": False, "error": "no such server"}
    return dict(portal_shared(["logs", name, "-n", str(PORTAL_LOG_LINES)],
                              {"ok": False, "unavailable": True,
                               "error": "group servers aren't set up on this machine yet"}), name=name)


def portal_msg(req):
    """The dashboard's inbox (JSON from root on stdin, as this user): the same marks and requests as `box msg`."""
    import sbmsg
    now, user = time.time(), ME.pw_name
    root = sbmsg.mail_root()
    inbox, sent = os.path.join(root, user), os.path.join(root, user, "sent")
    op = req.get("op")
    st = sbmsg.load_state(ME.pw_dir, user)

    def card(m):
        c = {k: m.get(k) for k in ("id", "from", "to", "title", "level", "due", "status", "ts", "count", "reply_to",
                                   "seen")}
        c["context"] = str((m.get("brief") or {}).get("context") or "")[:600]
        c["due_text"] = sbmsg.fmt_due(m["due"], now) if m.get("due") else ""
        c["read"] = m["id"] in st["read"]
        return c
    if op == "inbox":
        every = sbmsg.list_dir(inbox)
        missing = sbmsg.unmirrored(st, {m["id"] for m in every})
        if missing:  # older marks root hasn't mirrored yet: tell it, so Telegram's /inbox agrees
            shared_request({"action": "msg-done", "ids": missing, "done": True}, 0)
        msgs = sorted((m for m in every if m["id"] not in st["done"]), key=lambda m: sbmsg.sort_key(m, now))
        mine = sorted(sbmsg.list_dir(sent), key=lambda m: -(m.get("ts") or 0))[:5]
        answered = {m.get("reply_to"): m.get("status") or "replied" for m in sbmsg.list_dir(inbox) if m.get("reply_to")}
        out = [dict(card(m), answer=answered.get(m["id"], "")) for m in mine]
        return {"ok": True, "messages": [card(m) for m in msgs[:20]], "open": len(msgs), "sent": out,
                "people": sbmsg.recipients(sb, CFG), "you": user}
    if op == "send":
        try:
            to = sbmsg.resolve(sb, CFG, str(req.get("to") or ""))
            m = {"action": "msg", "to": to, "title": str(req.get("title") or "")[:200],
                 "level": req.get("level") if req.get("level") in sbmsg.LEVELS else "normal",
                 "brief": {"context": str(req.get("context") or "")[:sbmsg.TEXT_MAX], "via": "web"}}
            if req.get("due"):
                m["due"] = sbmsg.parse_due(str(req["due"])[:60], now)
        except (sbmsg.MsgError, ValueError) as e:
            return {"ok": False, "error": str(e)}
        return shared_request(m)
    mid = str(req.get("id") or "")
    m = sbmsg._load(os.path.join(inbox, f"{mid}.json")) if sbmsg.ID_RE.match(mid) else None
    if not m:
        return {"ok": False, "error": "that message isn't in your inbox any more"}
    if op == "seen":
        if mid not in st["read"]:
            st["read"][mid] = int(now)
            shared_request({"action": "msg-seen", "ids": [mid]}, 0)
        sbmsg.save_state(ME.pw_dir, st)
        return {"ok": True}
    if op in ("done", "reply"):
        text = str(req.get("text") or "").strip()
        r = {"action": "msg", "reply_to": mid, "brief": {"context": text[:sbmsg.TEXT_MAX], "via": "web"}}
        if op == "done":
            r["status"] = "done"
        elif not text:
            return {"ok": False, "error": "write a reply first"}
        elif len(text) <= sbmsg.TITLE_MAX:
            r["title"] = text
        res = shared_request(r)
        if res.get("ok"):
            st["read"].setdefault(mid, int(now))
            if op == "done":
                st["done"][mid] = int(now)
                shared_request({"action": "msg-done", "ids": [mid], "done": True}, 0)
            sbmsg.save_state(ME.pw_dir, st)
            res["message"] = "Marked done; they'll see it." if op == "done" else "Reply sent."
        return res
    if op == "archive":
        st["done"][mid] = int(now)
        st["read"].setdefault(mid, int(now))
        sbmsg.save_state(ME.pw_dir, st)
        shared_request({"action": "msg-done", "ids": [mid], "done": True}, 0)
        return {"ok": True, "message": "Cleared from your inbox."}
    return {"ok": False, "error": "unknown action"}


def portal_where(req):
    """The dashboard's "where is everyone" card and your own status."""
    import sbmsg
    import sbwhere
    now = time.time()
    if req.get("op") == "private":  # the "others see: active 2h ago · Hide" toggle
        res = shared_request({"action": "presence", "private": bool(req.get("private"))})
        if res.get("ok"):
            res["message"] = ("Hidden. Others no longer see when you were last active." if req.get("private") else
                              "Others can see when you were last active again.")
        return res
    if req.get("op") == "set":
        r = {"action": "presence"}
        if req.get("clear"):
            r["clear"] = True
        else:
            r["status"] = str(req.get("status") or "")[:200]
            if req.get("until"):
                try:
                    r["until"] = sbmsg.parse_due(str(req["until"])[:60], now)
                except ValueError as e:
                    return {"ok": False, "error": str(e).replace("due:", "until:")}
        res = shared_request(r)
        if res.get("ok"):
            res["message"] = "Status cleared." if req.get("clear") else "Status saved. " + res.get("message", "")
        return res
    d = sbwhere.load()
    people = sbmsg.recipients(sb, CFG)
    return {"ok": True, "you": ME.pw_name, "people": [sbwhere.view(u, d.get(u) or {}, now) for u in people]}


def cmd_portal(a):
    try:
        if a.action == "status":
            out = portal_status()
            try:  # the page shows them, so save it a round trip
                out["servers"] = portal_serve_ls()["servers"]
            except (OSError, subprocess.SubprocessError):
                out["servers"] = None
            try:
                out["running"] = portal_running()
            except Exception:  # noqa: BLE001 - the rest of the dashboard must still load
                out["running"] = None
        elif a.action == "running-stop":
            out = portal_running_stop(a.key, force=a.arg == "force")
        elif a.action == "janitor-item" and a.arg in ("keep", "stop"):  # the Cleanup card's Keep / Stop
            out = janitor_keep(a.key) if a.arg == "keep" else janitor_stop(a.key)
        elif a.action == "serve-ls":
            out = portal_serve_ls()
        elif a.action == "serve-ctl" and a.arg in PORTAL_SERVER_OPS:
            out = portal_serve_ctl(a.key, a.arg)
        elif a.action == "serve-logs":
            out = portal_serve_logs(a.key)
        elif a.action == "serve-set" and a.arg and ":" in a.arg:  # keep:on|off, hackathon:pause|keep
            out = portal_serve_set(a.key, *a.arg.split(":", 1))
        elif a.action == "serve-describe":  # the dashboard's "Add a description" (JSON on stdin: about, importance)
            try:
                req = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                req = None
            out = portal_serve_describe(a.key, req) if isinstance(req, dict) else {"ok": False, "error": "bad request"}
        elif a.action == "shared-describe":  # a group server's description (the text on stdin)
            out = portal_shared_describe(a.key, sys.stdin.read(4096))
        elif a.action == "running-ok" and a.key:  # "Still need it?" -> Keep it: don't ask again for a week
            out = portal_running_ok(a.key)
        elif a.action == "project-keep" and a.key:  # "Soon moved to the archive" -> Keep it
            out = portal_project_keep(a.key)
        elif a.action == "issues" and a.key in ("on", "off"):  # problem reports on or off
            out = {"ok": True, "message": set_issues(a.key == "on"), "issues_on": a.key == "on"}
        elif a.action == "shared-ls":
            out = portal_shared_ls()
        elif a.action == "shared-ctl" and a.arg in PORTAL_SERVER_OPS:
            out = portal_shared_ctl(a.key, a.arg)
        elif a.action == "shared-logs":
            out = portal_shared_logs(a.key)
        elif a.action in ("t3-start", "t3-pair"):
            peer = str(a.key or "").removeprefix("from-") if str(a.key or "").startswith("from-") else ""   # another machine links itself
            out = portal_t3(a.action == "t3-pair", app=a.key == "app", label=link_label(peer) if sb.BOX_NAME_RE.fullmatch(peer) else None)
        elif a.action == "t3-app-here":  # another machine's t3_app_fleet asking (JSON on stdin: email, ts_id, login)
            try:
                ident = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                ident = {}
            ident = ident if isinstance(ident, dict) else {}
            out = t3_app_here({k: str(ident.get(k) or "")[:200] for k in ("email", "ts_id", "login")},
                              phone=phone_hours(ident["phone"]) if ident.get("phone") else 0)
        elif a.action == "t3-tell":
            import sbtell
            out = sbtell.receive(sys.stdin, sb.boxes(CFG))
        elif a.action == "t3-chat":  # agent chat in Telegram (sbboxchat.py; JSON on stdin)
            try:
                req = json.loads(sys.stdin.read(200000) or "{}")
            except ValueError:
                req = {}
            out = t3_chat(req if isinstance(req, dict) else {})
        elif a.action == "t3-pair-all":  # the dashboard's all-machines setup prompt
            out = t3_app_fleet()
        elif a.action == "login-start" and a.key in PORTAL_LOGINS:
            if a.key == "claude" and a.arg == "local":  # an older machine explicitly requested a private login
                error = claude_own(True)
            else:
                error = ""
            out = {"ok": False, "error": error} if error else portal_login_start(a.key, console=a.arg == "console")
        elif a.action == "login-fix" and a.key == "claude":
            out = claude_use_machines()
        elif a.action == "logout" and a.key in ACCOUNT_KEYS:
            out = portal_logout(a.key)
        elif a.action == "login-code" and a.key in PORTAL_LOGINS:
            out = portal_login_code(a.key, sys.stdin.read(4096))
        elif a.action == "add-key":
            out = portal_add_key(sys.stdin.read(8192))
        elif a.action == "login-check" and a.key in PORTAL_LOGINS:
            out = portal_login_wait(a.key, 5)
        elif a.action == "restore" and a.key:
            r = subprocess.run([sys.executable, "-I", BOX, "restore", a.key, "--json"],
                               capture_output=True, text=True, errors="replace", timeout=120)
            out = ({"ok": True, "message": f"Restored {a.key} to your home folder."} if r.returncode == 0 else
                   {"ok": False, "error": (r.stderr.strip().removeprefix("box restore: ") or "couldn't restore it")[:300]})
        elif a.action == "projects" and a.key and a.arg in ("on", "off"):  # the dashboard's Projects card
            import sbprojects
            ok, msg = sbprojects.set_choice(HOME, a.key, a.arg == "on")
            out = {"ok": ok, "message" if ok else "error": msg}
        elif a.action in ("peer-login", "peer-check") and a.key in PEER_LOGINS + ACCOUNT_KEYS:
            box = a.arg if a.arg and sb.BOX_NAME_RE.fullmatch(a.arg) else None
            if a.key not in PEER_LOGINS and not box:
                out = {"ok": False, "error": "say which machine"}
            else:
                out = portal_peer_login(a.key, check=a.action == "peer-check", box=box)
        elif a.action in ("peer-code", "peer-logout") and a.key in ACCOUNT_KEYS and a.arg \
                and sb.BOX_NAME_RE.fullmatch(a.arg):
            out = (portal_peer_code(a.key, a.arg, sys.stdin.read(4096)) if a.action == "peer-code"
                   else portal_peer_logout(a.key, a.arg))
        elif a.action == "crash-list":  # federation: the machine that fixes crashes fetches this one's
            try:
                req = json.loads("" if sys.stdin.isatty() else sys.stdin.read(1 << 20) or "{}")
            except ValueError:
                req = {}
            out = crash_list(req) if is_t3_owner() else {"ok": False, "error": "only the owner"}
        elif a.action in PORTAL_PROBLEMS:  # federation: the main machine's pass over everyone's problems
            try:
                req = json.loads("" if sys.stdin.isatty() else sys.stdin.read(1 << 20) or "{}")
            except ValueError:
                req = {}
            out = PORTAL_PROBLEMS[a.action](req) if is_t3_owner() else {"ok": False, "error": "only the owner"}
        elif a.action == "skills-repo-hook" and a.key in ("check", "pull"):  # GitHub's message, from root
            import sbskillsrepo as sr
            msg = skills_repo_hook_msg()
            if not msg:
                out = {"ok": False, "error": "bad signature"}
            elif a.key == "check":
                out = {"ok": True}
            elif not sr.push_matters(msg[0], msg[2]):
                out = {"ok": True, "pulled": False}
            else:
                st = skills_repo_sync(force=True, nudged=True)
                if (st.get("hook") or {}).get("ok"):  # a signed message came through: the webhook works
                    st["hook"]["seen"] = int(time.time())
                    sb.write_json(skills_repo_paths()[2], st, mode=0o600)
                out = {"ok": True, "pulled": True, "state": st, "machines": skills_repo_nudge(sorted(fed_peers()))}
        elif a.action == "skills-repo-pull":  # federation: a webhook brought a push to another of their machines
            out = {"ok": True, "state": skills_repo_sync(force=True, nudged=True)} if skills_repo_conf()["repo"] \
                else {"ok": False, "error": "no skills repo here"}
        elif a.action == "skills-repo-info":  # federation: which skills repo here, chosen when
            out = dict(skills_repo_conf(), ok=True, state=sb.read_json(skills_repo_paths()[2], {}) or {})
        elif a.action == "skills-repo-put":  # federation: a newer choice from another of this person's machines
            import sbskillsrepo as sr
            try:
                req = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                req = {}
            repo = str(req.get("repo") or "") if isinstance(req, dict) else ""
            ts = int(req.get("ts") or 0) if isinstance(req, dict) else 0
            if repo and sr.parse_repo(repo) != repo or not 0 < ts < time.time() + 600:
                out = {"ok": False, "error": "bad request"}
            elif ts <= skills_repo_conf()["ts"]:
                out = {"ok": True, "kept": True, "state": sb.read_json(skills_repo_paths()[2], {}) or {}}
            else:
                out = {"ok": True, "state": skills_repo_set(repo, ts)}
        elif a.action == "skills-repo" and a.key:  # the dashboard's "Your skills": a repo, or off
            import sbskillsrepo as sr
            repo = "" if a.key == "off" else sr.parse_repo(a.key)
            if repo is None:
                out = {"ok": False, "error": "That isn't a GitHub repo. Write it as name/skills or paste its link."}
            else:
                st = skills_repo_set(repo)
                others = skills_repo_push(sorted(fed_peers()))
                ready = [me_box()] + [m for m, r in others.items() if r.get("repo") and not r.get("error")]
                out = {"ok": not st.get("error"), "here": st, "machines": others,
                       "message": ("Your skills repo is off; its skills were removed (your own stay)." if not repo
                                   else f"{len(st.get('skills') or [])} skills from {repo} are ready on "
                                   + ", ".join(ready) + ". New agent sessions pick them up."),
                       "error": st.get("error") or ""}
        elif a.action == "claude-token-info":  # federation, machines on an older treehouse (never the token itself)
            out = claude_token_info()
        elif a.action == "accounts-info":  # federation: every provider's group and sign-in age here
            out = accounts_info()
        elif a.action == "account-put":  # federation: a newer sign-in from a machine in the same group
            try:
                req = json.loads(sys.stdin.read(ACCOUNT_MAX * 2) or "{}")
            except ValueError:
                req = {}
            out = account_put(req)
        elif a.action == "claude-group-set" and a.key and (a.key == "-" or GROUP_RE.fullmatch(a.key)):
            error = set_claude_group("" if a.key == "-" else a.key)  # an older machine's request
            out = {"ok": not error, "error": error}
        elif a.action == "account-group-set" and a.key in ACCOUNT_FILES and a.arg \
                and (a.arg == "-" or GROUP_RE.fullmatch(a.arg)):
            error = set_account_group(a.key, "" if a.arg == "-" else a.arg)  # another machine's account_share
            out = {"ok": not error, "error": error}
        elif a.action == "account-push" and a.key in ACCOUNT_FILES:  # this machine has the group's newest sign-in
            notes, peers = [], fed_peers()     # arg: only the machine that asks (an older treehouse sends to all)
            account_push([a.arg] if a.arg in peers else sorted(peers), notes, keys=(a.key,))
            out = {"ok": True, "notes": notes}
        elif a.action == "account-changed" and a.key == "codex":  # its file changed (the unit from codex_watch)
            codex_changed()
            out = {"ok": True}
        elif a.action == "account-fresh" and a.key == "codex":  # codex's launcher, when this machine's copy is old
            codex_start()
            out = {"ok": True}
        elif a.action == "account-noted" and a.key == "codex":  # codex's launcher, before a sign-out
            codex_observe()
            out = {"ok": True}
        elif a.action == "account-renew" and a.key == "codex":  # the unit that renews (codex_watch writes it)
            codex_pass()
            out = {"ok": True}
        elif a.action == "account-renew-ok" and a.key == "codex":  # another machine asks before it renews
            try:
                req = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                req = {}
            out = codex_promise(req)
        elif a.action == "claude-push":
            notes = []
            claude_push(sorted(fed_peers()), notes)
            out = {"ok": True, "notes": notes}
        elif a.action == "account-share" and a.key in ACCOUNT_FILES and a.arg:  # dashboard: one machine's subscription
            choice, _, box = a.arg.partition(":")
            out = account_share(a.key, choice, box if sb.BOX_NAME_RE.fullmatch(box) else None)
        elif a.action == "claude-token-put":  # federation: a newer token from another of this person's boxes
            try:
                req = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                req = {}
            out = account_put({"key": "claude", "group": req.get("group") or "", "age": req.get("mtime"),
                               "text": req.get("token")}) if isinstance(req, dict) else {"ok": False, "error": "bad token"}
        elif a.action == "team":
            try:
                req = json.loads(sys.stdin.read(16 << 10) or "{}")
            except ValueError:
                req = None
            out = portal_team(req) if isinstance(req, dict) else {"ok": False, "error": "bad request"}
        elif a.action == "team-work":  # the dashboard's Team work card: a summary of the boards this account is on
            import sbteamview
            out = sbteamview.answer(CFG, ME.pw_name, ME.pw_uid, HOME, time.time())
        elif a.action == "history":  # the dashboard's History tab: only reads ~/me (JSON on stdin)
            import sbhistory
            try:
                req = json.loads(sys.stdin.read(4096) or "{}")
            except ValueError:
                req = None
            out = sbhistory.answer(HOME, req, sbhistory.site_env(HOME, CFG)) if isinstance(req, dict) else {"ok": False, "error": "bad request"}
        elif a.action in ("msg", "where"):
            try:
                req = json.loads(sys.stdin.read(16 << 10) or "{}")
            except ValueError:
                req = None
            out = ((portal_msg if a.action == "msg" else portal_where)(req) if isinstance(req, dict)
                   else {"ok": False, "error": "bad request"})
        else:
            out = {"ok": False, "error": "unknown action"}
    except (OSError, subprocess.SubprocessError) as e:
        out = {"ok": False, "error": f"Something went wrong on this machine ({type(e).__name__}: {e})"[:300]}
    print(json.dumps(out))


LOGIN_KEYS = ("claude", "codex", "gh", "antigravity", "t3connect")


def cmd_login(a):
    """The dashboard's login buttons (Claude, ChatGPT, GitHub, Google for Antigravity, the T3 app), as commands.
    Start prints a link (and for some a code to type there); for Claude/Antigravity the page then shows a code that
    goes back in with --code (read from stdin). --check waits a few seconds for a finished login."""
    if not a.key or a.key in ACCOUNT_FILES and getattr(a, "machines", False):
        rows = {k: {"label": PORTAL_LOGINS[k][0], "ok": bool(portal_logged_in(k))} for k in LOGIN_KEYS
                if shutil.which(PORTAL_LOGINS[k][1][0])}
        for k, r in rows.items():
            if k in ("claude", "codex"):
                r["state"] = sign_in_state(k)
                r["verified"] = r["state"] == "verified"
            if r["ok"] and k in ACCOUNT_KEYS + ("gh",):
                r["account"] = login_account(k)
        groups = account_groups(a.key) if a.key and len(sb.boxes(CFG)) > 1 else {}
        if a.json:
            print(json.dumps({"ok": True, "logins": rows,
                              "machines": {m: {"group": v["group"], "signed_in": v["signed_in"], "state": v.get("state"),
                                               "waits_for": v.get("waits") or []}
                                           for m, v in groups.items()}}))
        else:
            for k, r in rows.items():
                if k in ("claude", "codex") and not r["verified"]:
                    hint = f"saved, not verified: box login {k} --check" if r["state"] == "saved" else f"sign in: box login {k}"
                    print(f"  {k:<12} {r['label']:<22} " + hint)
                    continue
                print(f"  {k:<12} {r['label']:<22} " + (("logged in" + (f" as {r['account']}" if r.get("account") else ""))
                                                         if r["ok"] else "not yet: box login " + k))
            if groups:
                print(f"{ACCOUNT_LABELS[a.key]} subscriptions (machines in one group share a sign-in):")
                for g in dict.fromkeys(v["group"] for v in groups.values()):
                    ms = sorted(m for m, v in groups.items() if v["group"] == g)
                    print(f"  {g or 'shared'}: " + ", ".join(
                        m + (" (saved, not verified)" if groups[m].get("state") == "saved" else
                             "" if groups[m]["signed_in"] else " (not signed in)") for m in ms))
                off = sorted({w for v in groups.values() for w in v.get("waits") or []})
                if off:
                    print(f"{', '.join(off)} {'has' if len(off) == 1 else 'have'} been off since the update. Turn {'it' if len(off) == 1 else 'them'} on "
                          "once, so the machines can check who shares with whom.\n"
                          "  If they should all share, don't wait: " + ", then ".join(
                              f"box login {a.key} --share-with all --on {m}" for m, v in sorted(groups.items()) if v.get("waits")))
                print(f"Move one: box login {a.key} --share-with all|none|MACHINE [--on MACHINE]")
            print("Linked machines share AI subscriptions by default. For a private sign-in: box login KEY --share-with none --on MACHINE")
        return
    a.on, a.logout = getattr(a, "on", None), getattr(a, "logout", False)
    if getattr(a, "share_with", None):
        if a.key not in ACCOUNT_FILES:
            sys.exit(f"box login: --share-with is for {', '.join(ACCOUNT_FILES)}")
        return emit(account_share(a.key, a.share_with, a.on), a.json)
    if getattr(a, "fix", False):
        if a.key != "claude":
            sys.exit("box login: --fix is for claude")
        if a.on and a.on != me_box():
            if a.on not in fed_peers():
                sys.exit(f"box login: {a.on} isn't connected to this machine")
            return emit(fed_send_json(a.on, "box _portal login-fix claude", timeout=120), a.json)
        return emit(claude_use_machines(), a.json)
    if a.on or a.logout:
        if a.key not in ACCOUNT_KEYS + (PEER_LOGINS if not a.logout else ()):
            sys.exit(f"box login: --on / --logout work for: {', '.join(ACCOUNT_KEYS)}" + ("" if a.logout else ", t3connect"))
        here = not a.on or a.on == me_box()
        if a.logout:
            res = portal_logout(a.key) if here else portal_peer_logout(a.key, a.on)
            return emit(res, a.json)
        if not here:
            if a.code:
                res = portal_peer_code(a.key, a.on, read_secret("Code from the sign-in page: "))
                return emit(res, a.json)
            res = portal_peer_login(a.key, check=a.check, box=a.on)
            if not res.get("ok"):
                return emit(res, a.json)
            r = (res.get("boxes") or [{}])[0]
            if a.json:
                print(json.dumps(dict(r, ok=not r.get("error"))))
                return
            if r.get("done"):
                print(f"{PORTAL_LOGINS[a.key][0]}: signed in on {a.on}.")
            elif r.get("url"):
                print(f"Open {r['url']}" + (f"\nand enter the code {r['code']}" if r.get("code") else "")
                      + (f"\nThen paste the code it shows: box login {a.key} --on {a.on} --code (reads it from stdin)"
                         if r.get("paste") else f"\nThen: box login {a.key} --on {a.on} --check"))
            else:
                sys.exit(r.get("error") or "not signed in there yet")
            return
    if a.other_boxes:
        if a.key not in PEER_LOGINS:
            sys.exit(f"--other-boxes works for: {', '.join(PEER_LOGINS)} (Claude and GitHub are copied by themselves)")
        res = portal_peer_login(a.key, check=a.check)
        if a.json:
            print(json.dumps(res))
            return
        for r in res.get("boxes") or []:
            print(f"  {r['box']}: " + ("done" if r.get("done") else
                                      f"open {r['url']}" + (f" and enter {r['code']}" if r.get("code") else "")
                                      if r.get("url") else r.get("error") or "not yet"))
        if not res.get("boxes"):
            print("No other machines answer over SSH yet (box boxes).")
        return
    if a.code:
        res = portal_login_code(a.key, read_secret("Code from the sign-in page: "))
    elif a.check:
        res = portal_login_wait(a.key, 5)
    else:
        res = portal_login_start(a.key, console=a.console)
    label = PORTAL_LOGINS[a.key][0]
    if res.get("ok") and res.get("done"):
        return emit(res, a.json, f"{label}: logged in.")
    if res.get("ok") and res.get("url"):
        text = (f"Open {res['url']}" + (f"\nand enter the code {res['code']}" if res.get("code") else "")
                + (f"\nThen paste the code it shows: box login {a.key} --code (reads it from stdin)"
                   if res.get("paste") else f"\nThen: box login {a.key} --check"))
        return emit(res, a.json, text)
    emit(res, a.json)


def cmd_ssh_key(a):
    """Add a public key to this account (the Account tab's "Add an SSH key yourself"); the key comes on stdin."""
    emit(portal_add_key(sys.stdin.read(8192)), a.json, "SSH key added.")
