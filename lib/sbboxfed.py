"""The same person's other machines, as this user (root's `sharedbox-admin fed-sync` runs these; lib/sbfed.py)."""

import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time

import sbcommon as sb
from sbboxcore import (
    CFG, FED_KEY, FED_STATE, HOME, ME, T3_UNIT, fed_nudge, fed_peers, fed_read, fed_remote_json, fed_send, fed_send_json,
    fed_reachable, fed_ssh, me_box, sctl, user_env)
from sbboxagents import gh_ok, git_ident
from sbboxt3 import t3_env, t3_error_line, t3_ports, t3_running_version, t3_up
from sbboxskills import skills_repo_conf, skills_repo_push
from sbboxaccounts import ACCOUNT_FILES, ACCOUNT_KEYS, EMAIL_RE, GROUP_RE, account_push, portal_logged_in


def ts_dns_name(ip):
    """The MagicDNS name (machine.tailnet.ts.net) of the Tailscale peer with this IPv4, or "". `t3 environment link`
    refuses plain http to a bare 100.x address (T3 counts only *.ts.net names and Tailscale IPv6 as tailnet), and
    T3 listens on the IPv4 only; the name resolves to that IPv4 on the machines, so it passes and connects."""
    for p in ((sb.tailscale_status() or {}).get("Peer") or {}).values():
        if ip in (p.get("TailscaleIPs") or ()):
            name = str(p.get("DNSName") or "").rstrip(".")
            return name if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net", name) else ""
    return ""


def fed_link_peer(peer, ip, home, notes, me="", force=False):
    """One other machine: can we log in; T3 there linked into T3 here; GitHub token + git identity (from the home
    box only); which agent logins are missing there. me: this machine's name in BOXES."""
    out = {"ssh": False}
    if not fed_reachable(peer):
        notes.append(f"can't ssh to {peer} yet")
        return out
    out["ssh"] = True
    if home and gh_ok():  # a GitHub OAuth token doesn't rotate: the same one works on both machines
        st = fed_send_json(peer, "box _portal status", timeout=60)
        if st.get("logins") and not st["logins"].get("gh", {}).get("ok"):
            tok = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=20).stdout.strip()
            if tok:
                r = fed_send(peer, "gh auth login --hostname github.com --git-protocol https --with-token && "
                                   "gh auth setup-git", input_text=tok + "\n", timeout=60)
                out["gh"] = r.returncode == 0
                if r.returncode == 0:
                    notes.append(f"GitHub login copied to {peer}")
    # AI sign-ins, copied only between machines in the same group for that provider (account_group); the newest
    # copy wins: whichever machine has a newer one pushes it.
    account_push([peer], notes)
    # the skills repo chosen on any machine: the newest choice wins (each machine pulls it itself)
    if skills_repo_conf()["ts"]:
        for m, r in skills_repo_push([peer]).items():
            if r.get("changed"):
                notes.append(f"skills repo set up on {m}")
    if home:
        name, email = git_ident()
        if name and email:
            q = shlex.quote
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):  # tried again at the next pass
                fed_ssh(peer, f"git config --global user.name >/dev/null || git config --global user.name {q(name)}; "
                              f"git config --global user.email >/dev/null || git config --global user.email {q(email)}",
                        timeout=30)
    st = fed_remote_json(peer, "box _portal status", timeout=60)
    # T3: link the other box's T3 into this one (each box does this, so the link goes both ways)
    if shutil.which("t3") and t3_ports():  # friends, and the owner once their T3 runs under `box t3`
        out["t3"] = fed_link_t3(peer, ip, st, notes, me, force)
    out.update(fed_peer_view(st))
    if isinstance(st.get("account_groups"), dict):
        out["account_groups"] = {k: v for k, v in st["account_groups"].items() if k in ACCOUNT_FILES
                                 and isinstance(v, str) and (v == "" or GROUP_RE.fullmatch(v))}
    out["claude_own"] = bool(st.get("claude_own"))
    if isinstance(st.get("claude_group"), str):
        out["claude_group"] = st["claude_group"]
    return out


def fed_peer_view(st):
    """What this account remembers of another machine, from its `box _portal status`: which sign-ins are done there."""
    out, there = {}, {k: v.get("ok") for k, v in (st.get("logins") or {}).items()}
    out["missing_logins"] = [k for k in ("claude", "codex") if portal_logged_in(k) and there.get(k) is False]
    out["logins"] = {k: bool(v) for k, v in there.items() if k in PEER_LOGINS + ("claude", "gh", "antigravity")}
    acc = st.get("accounts") if isinstance(st.get("accounts"), dict) else {}
    out["accounts"] = {k: v for k, v in acc.items() if k in ACCOUNT_KEYS and isinstance(v, str)
                       and (EMAIL_RE.fullmatch(v) or v == "an API key")}
    return out


T3_LINKS = os.path.join(HOME, ".sharedbox", "t3-links.json")  # per other machine: link expiry, failed tries (sbfed)
T3_ID_RENEW = os.path.join(HOME, ".sharedbox", "t3-id-renew")  # the T3 identity to replace once T3 is stopped


def fed_link_t3(peer, ip, st, notes, me, force):
    """Link the T3 on `peer` into this account's T3 when the link is missing or ends within sbfed.RELINK_DAYS.
    st: `box _portal status` there. Never wakes a sleeping T3 (here or there) when the link it remembers is still
    good, and waits after failures (sbfed.link_skip). True if linked."""
    import sbfed
    lo = st.get("t3_port")     # its own word: an owner account's T3 can have another port there (OWNER_T3_PORT)
    lo = lo if isinstance(lo, int) and not isinstance(lo, bool) and 1024 <= lo < 65536 else t3_ports()[0]
    url = f"http://{ts_dns_name(ip) or ip}:{lo}"
    now = time.time()
    links = sb.read_json(T3_LINKS, {}) or {}
    links = links if isinstance(links, dict) else {}
    mem = links.get(peer) if isinstance(links.get(peer), dict) else {}
    peer_id = str(st.get("t3_id") or "")
    peer_id = peer_id if sbfed.T3_ID_RE.fullmatch(peer_id) else ""
    mine = t3_env_id()
    if peer_id and peer_id == mine:  # a cloned machine: T3 refuses to link itself
        if sbfed.renews_t3_id(me, peer):
            try:
                renewed = t3_id_renew(mine)
            except OSError:
                renewed = False
            notes.append(f"T3 here has the same identity as on {peer} (one machine was copied from the other): "
                         + ("gave it a new one" if renewed else "it gets a new one when it next sleeps"))
        else:
            notes.append(f"T3 here has the same identity as on {peer}: {peer} gives its T3 a new one")
        return False
    host, _, env = t3_env()
    why = sbfed.link_skip(mem, url, now, not t3_up(host, env), peer_id, force)
    if why:
        return why == "linked"

    def t3_links():
        try:
            return json.loads(subprocess.run(["t3", "environment", "list", "--json"], env=user_env(),
                                             capture_output=True, text=True, timeout=60).stdout or "[]")
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return []
    envs, ok = t3_links(), True
    if sbfed.link_due(envs, url, now):
        # its name on the session there says which machine opened it, so it can be ended when this machine is removed
        pr = fed_remote_json(peer, "box _portal t3-pair" + (f" from-{me}" if sb.BOX_NAME_RE.fullmatch(me or "") else ""), timeout=240)
        tok = sbfed.pair_token(pr.get("pair_url", ""))
        if tok:
            r = subprocess.run(sbfed.link_argv(url, tok), env=user_env(), capture_output=True, text=True,
                               timeout=120)
            ok, err = r.returncode == 0, t3_error_line(r.stderr or r.stdout)
            notes.append(f"T3 on {peer} linked" if ok else f"T3 link to {peer} failed: {err}")
            envs = t3_links() if ok else envs
        else:
            ok, err = False, f"no pairing code: {str(pr.get('error', ''))[:100]}"
            notes.append(f"T3 on {peer} didn't give a pairing code: {pr.get('error', '')[:100]}")
    if ok:
        links[peer] = sbfed.link_ok(url, sbfed.link_expiry(envs, url), peer_id)
    else:  # both sides' T3 as it was, for the agent that looks at links that keep failing (lib/sblinkfix.py)
        there = st.get("t3") if isinstance(st.get("t3"), dict) else {}
        links[peer] = sbfed.link_failed(
            mem, url, now, err, peer_id,
            here={"state": "running" if t3_up(host, env) else "asleep", "version": t3_running_version(), "id": mine},
            there={"state": there.get("state") or ("running" if there.get("running") else ""),
                   "version": str(there.get("version") or ""), "id": peer_id})
    try:
        sb.write_json(T3_LINKS, links, mode=0o600)
    except OSError:
        pass
    return ok


def t3_links_view(now=None):
    """This account's T3 links that are failing, with what the fixing agent did about them (lib/sblinkfix.py):
    {machine: {fails, since, why, next_try, due, filed, sent, result}}."""
    import sblinkfix
    links = sb.read_json(T3_LINKS, {}) or {}
    if not isinstance(links, dict) or not any(isinstance(v, dict) and v.get("fails") for v in links.values()):
        return {}
    return sblinkfix.own_view(links, me_box(), list(sb.boxes(CFG)), sb.read_json(sblinkfix.STATUS, {}) or {},
                              now or time.time())


def t3_id_renew_pending():
    """The tick, with T3 stopped: a new identity the federation pass asked for (a machine copied from another)."""
    if os.path.exists(T3_ID_RENEW):
        try:
            if t3_id_renew():
                print("T3 got a new identity (it had the same one as T3 on another machine)", file=sys.stderr)
        except OSError as ex:
            print(f"T3 identity: {ex}", file=sys.stderr)


def t3_env_id_path():
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "environment-id")


def t3_env_id():
    """This account's T3 identity (T3 makes it on its first start), or ""."""
    import sbfed
    try:
        with open(t3_env_id_path()) as f:
            v = f.read().strip()
    except OSError:
        return ""
    return v if sbfed.T3_ID_RE.fullmatch(v) else ""


def t3_id_renew(old=None):
    """Replace this account's T3 identity `old` (or the one an earlier pass asked for, in T3_ID_RENEW) with a new one,
    only while T3 is stopped: it reads the file when it starts. Keeps a copy of the old file and its format (the id
    and a newline) and mode. Until T3 stops, the request waits in T3_ID_RENEW for the tick. True once renewed."""
    import uuid
    if old is None:
        try:
            with open(T3_ID_RENEW) as f:
                old = f.read().strip()
        except OSError:
            return False
    path = t3_env_id_path()
    if not old or t3_env_id() != old:  # renewed already, or T3 never started here
        try:
            os.unlink(T3_ID_RENEW)
        except OSError:
            pass
        return False
    host, _, env = t3_env()
    stopped = not t3_up(host, env) and sctl("is-active", T3_UNIT, capture=True).stdout.strip() in ("inactive", "failed")
    if not stopped:
        os.makedirs(os.path.dirname(T3_ID_RENEW), exist_ok=True)
        with open(T3_ID_RENEW, "w") as f:
            f.write(old + "\n")
        return False
    mode = os.stat(path).st_mode & 0o7777
    shutil.copy2(path, f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    tmp = f"{path}.sb-new"
    with open(tmp, "w") as f:
        f.write(f"{uuid.uuid4()}\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    try:
        os.unlink(T3_ID_RENEW)
    except OSError:
        pass
    fed_nudge()  # link again from here soon, under the new identity
    return True


# Logins that can't be copied between boxes (a T3 Connect authorization belongs to one machine; OpenAI says a
# Codex auth.json must not be shared): the dashboard starts them on the person's other boxes at once and shows
# one approve link per box.
PEER_LOGINS = ("t3connect", "codex")


def fed_peer_note(peer, key, ok):
    """Remember a login's state on a peer between link passes (the dashboard's "Your machines" line)."""
    st = sb.read_json(FED_STATE, {}) or {}
    p = (st.setdefault("peers", {}).setdefault(peer, {}))
    p.setdefault("logins", {})[key] = bool(ok)
    sb.write_json(FED_STATE, st, mode=0o600)


def portal_peer_login(key, check=False, box=None):
    """Start (or check) a login on each of this person's other machines, or only on `box`. Each machine answers with its
    own sign-in link and code, or done. [{"box", "done", "url", "code", "paste", "error"}]
    Choosing where to open a sign-in doesn't change the subscription group."""
    peers = sorted(fed_peers())
    if box:
        if box not in peers:
            return {"ok": False, "error": f"{box} isn't connected to this machine yet. Machines connect by themselves "
                                          "within a few minutes; try again later."}
        peers = [box]
    out = []
    for peer in peers:
        cmd = f"box _portal {'login-check' if check else 'login-start'} {shlex.quote(key)}"
        r = fed_send_json(peer, cmd, timeout=90)
        row = {"box": peer, "done": bool(r.get("done"))}
        if r.get("done"):
            fed_peer_note(peer, key, True)
        elif r.get("ok") and r.get("url"):
            row.update(url=str(r["url"]), code=r.get("code") or "", paste=bool(r.get("paste")))
        elif check and r.get("state") in ("rejected", "unverified"):
            row["error"] = (f"Sign in again: box login {key} --on {peer}" if r["state"] == "rejected" else
                            f"Couldn't verify the sign-in. Try again: box login {key} --check --on {peer}")
            if r["state"] == "rejected":
                fed_peer_note(peer, key, False)
        elif not check or r.get("state") == "other-copy":
            row["error"] = str(r.get("error") or "no answer")[:400].replace("--fix (", f"--fix --on {peer} (")
        out.append(row)
    return {"ok": True, "boxes": out}


def portal_peer_code(key, box, code):
    """The code a Claude / Google sign-in page showed, for a login started on another machine."""
    if box not in fed_peers():
        return {"ok": False, "error": f"{box} isn't connected to this machine yet."}
    r = fed_send_json(box, f"box _portal login-code {shlex.quote(key)}", (code or "").strip()[:1000], timeout=90)
    if r.get("done") or (r.get("ok") and r.get("done") is not False and not r.get("error")):
        fed_peer_note(box, key, True)
        return {"ok": True, "done": True, "message": f"Signed in on {box}."}
    return {"ok": False, "error": str(r.get("error") or f"{box} didn't confirm the sign-in. Try again.")[:300]}


def portal_peer_logout(key, box):
    if box not in fed_peers():
        return {"ok": False, "error": f"{box} isn't connected to this machine yet."}
    r = fed_send_json(box, f"box _portal logout {shlex.quote(key)}", timeout=90)
    if r.get("ok"):
        fed_peer_note(box, key, False)
        st = sb.read_json(FED_STATE, {}) or {}
        ((st.get("peers") or {}).get(box) or {}).get("accounts", {}).pop(key, None)
        sb.write_json(FED_STATE, st, mode=0o600)
    return r if r.get("ok") else {"ok": False, "error": str(r.get("error") or f"{box} didn't answer.")[:300]}


def link_label(machine):
    return f"{machine} (linked machine)"


def fed_forget_peer(name, ip):
    """A machine left the linked ones: this account's T3 forgets its link to it, and the sessions it opened here end. ok: False
    when T3 couldn't be asked (fed-sync tries again)."""
    import sbconnect
    for path, part in ((FED_STATE, "peers"), (T3_LINKS, "")):
        st = sb.read_json(path, {}) or {}
        d = st.get(part) if part else st
        if isinstance(d, dict) and d.pop(name, None) is not None:
            sb.write_json(path, st, mode=0o600)
    db = os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "statev2.sqlite")
    if not shutil.which("t3") or not os.path.exists(db):
        return {"ok": True, "ended": 0}

    def t3(*args):
        r = subprocess.run(["t3", *args], env=user_env(), capture_output=True, text=True, timeout=60)
        return r.stdout if r.returncode == 0 else None
    try:
        envs, sessions = (json.loads(t3(*a) or "null") for a in (("environment", "list", "--json"), ("auth", "session", "list", "--json")))
        if not isinstance(envs, list) or not isinstance(sessions, list):
            return {"ok": False, "error": "T3 didn't answer"}
        hosts = {ip, ts_dns_name(ip) if ip else ""} - {""}
        old = [str(e.get("environmentId")) for e in envs if isinstance(e, dict)
               and any(sbconnect.url_host(u) in hosts for u in e.get("urls") or [])]
        opened = [str(s.get("sessionId")) for s in sessions if isinstance(s, dict) and isinstance(s.get("client"), dict)
                  and (s["client"].get("label") == link_label(name)
                       or ip and str(s["client"].get("ipAddress") or "").removeprefix("::ffff:") == ip)]
        ok = all([t3("environment", "unlink", x) is not None for x in old] + [t3("auth", "session", "revoke", x) is not None for x in opened])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"ok": False, "error": "T3 didn't answer"}
    return {"ok": ok, "ended": len(opened), "unlinked": len(old)}


def cmd_fed_user(a):
    import sbfed
    try:
        req = json.loads(sys.stdin.read(1 << 20) or "{}")
    except ValueError:
        req = {}
    os.umask(0o077)
    if a.action == "prepare":  # make the machine-to-box key once; report it (and, on the home box, laptop keys)
        os.makedirs(os.path.dirname(FED_KEY), mode=0o700, exist_ok=True)
        if not os.path.exists(FED_KEY):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                            f"{ME.pw_name}@{socket.gethostname()} treehouse", "-f", FED_KEY],
                           capture_output=True, timeout=30)
        own = sbfed.own_keys(fed_read(os.path.join(HOME, ".ssh", "authorized_keys"))) if req.get("home") else []
        print(json.dumps({"ok": True, "pubkey": fed_read(FED_KEY + ".pub").strip(), "own_keys": own}))
    elif a.action == "apply":  # the managed blocks: authorized_keys, ~/.ssh/config, pinned host keys
        d = os.path.join(HOME, ".ssh")
        os.makedirs(d, mode=0o700, exist_ok=True)
        keys = [k for k in (sbfed.clean_key(x) for x in req.get("keys") or []) if k]
        ssh = [ln for ln in req.get("ssh") or [] if isinstance(ln, str) and "\n" not in ln]
        kh = [ln for ln in req.get("known_hosts") or [] if isinstance(ln, str) and "\n" not in ln]
        for path, lines in ((os.path.join(d, "authorized_keys"), keys), (os.path.join(d, "config"), ssh)):
            cur = fed_read(path)
            new = sbfed.managed_block(cur, lines)
            if new != cur:
                sbfed.write_private(path, new)
        sbfed.write_private(os.path.join(d, "treehouse_known_hosts"), "".join(ln + "\n" for ln in kh))
        print(json.dumps({"ok": True}))
    elif a.action == "link":
        notes, peers = [], {}
        for peer, ip in (req.get("peers") or {}).items():
            if not (sb.BOX_NAME_RE.fullmatch(str(peer)) and sb.BOX_IP_RE.fullmatch(str(ip))):
                continue
            if req.get("only_t3"):  # `box friends relink`: T3 links only, nothing else in the account
                peers[peer] = {"ssh": fed_reachable(peer)}
                if not peers[peer]["ssh"]:
                    notes.append(f"can't ssh to {peer}")
                    continue
                st = fed_remote_json(peer, "box _portal status", timeout=60)
                if req.get("note") and st.get("logins"):
                    peers[peer].update(fed_peer_view(st))
                if shutil.which("t3") and t3_ports():
                    fed_link_t3(peer, ip, st, notes, str(req.get("self") or ""), bool(req.get("force", True)))
                continue
            peers[peer] = fed_link_peer(peer, ip, bool(req.get("home")), notes, str(req.get("self") or ""),
                                        bool(req.get("force")))
        if req.get("only_t3") and req.get("note"):   # the owner: which machines answer and what is signed in there, never
            # a copy of a sign-in; who shares a subscription stays as it was chosen
            old = (sb.read_json(FED_STATE, {}) or {}).get("peers") or {}
            for peer, v in peers.items():
                was = old.get(peer) if isinstance(old.get(peer), dict) else {}
                peers[peer] = {**{k: was[k] for k in ("account_groups", "claude_group", "claude_own") if k in was}, **v}
        if not req.get("only_t3") or req.get("note"):
            sb.write_json(FED_STATE, {"ts": int(time.time()), "self": req.get("self"), "peers": peers}, mode=0o600)
        links = sb.read_json(T3_LINKS, {}) or {}
        failed = {p: str(links[p].get("why") or "")[:200] for p in peers if isinstance(links.get(p), dict) and links[p].get("fails")}
        print(json.dumps({"ok": True, "notes": notes, "away": sorted(p for p, v in peers.items() if not v.get("ssh")), "t3_failed": failed}))
    elif a.action == "forget":
        name, ip = str(req.get("name") or ""), str(req.get("ip") or "")
        print(json.dumps(fed_forget_peer(name, ip) if sb.BOX_NAME_RE.fullmatch(name) and (not ip or sb.BOX_IP_RE.fullmatch(ip)) else
                         {"ok": False, "error": "bad request"}))
    else:
        print(json.dumps({"ok": False, "error": "unknown action"}))
