"""Everything dropped for root: joins, portal actions, messages, group servers, the owner account's requests."""

from concurrent.futures import ThreadPoolExecutor
import glob
import json
import os
import pwd
import subprocess
import sys
import threading
import time

import sbcommon as sb
import sbfed
import sbmsg
import sbpower
import sbshared
import sbteam
from sbadmincore import (
    FED_SIGNERS, _secure_dir, account_lock, admin_uids, box_portal, die, drop_entries, fed_me, gate_consume, gate_prune,
    read_untrusted, share_skill, shared_uids)
from sbadminpublic import cf_access, cf_email, cf_mode
from sbadminaccounts import create_user, handle_boost
from sbadmininvites import InviteError, TAILSCALE_NOTE, auto_username, invite_account, public_invite, tailscale_invite
from sbadmintelegram import handle_msg, handle_presence, handle_telegram
from sbadminpower import POWER_NONCES, power_lock, power_note_hold, power_off_here, power_status_here, power_wake_here
from sbadminfed import record_here
from sbadminmain import fed_take_main, main_check_here
from sbadminjoin import handle_peer_join, sync_here, unlinked_here
from sbadminowner import FRIENDS_ACTIONS, backup_peer, friends_action
from sbadminportal import handle_owner_pair, handle_portal, handle_team

BACKUP_REQ_MAX = 80_000   # `box backup forget` takes up to 1000 snapshot IDs of 64 characters


def process_admin_drop(cfg):
    """Requests from ADMIN_USERS accounts, without sudo (`box invite`).

    Anyone can create a file in the drop box (1733), so the file's owner is the identity: only
    files owned by an ADMIN_USERS account are acted on. The answer goes to admin-replies/<id>.json,
    owned by and readable only by that account.
    """
    _secure_dir(sb.ADMIN_DROP, 0o1733)
    _secure_dir(sb.ADMIN_REPLIES, 0o711)
    admins = admin_uids(cfg)
    for path in drop_entries(sb.ADMIN_DROP):
        rid = os.path.basename(path)[:-5]
        try:
            owner = os.lstat(path).st_uid
        except FileNotFoundError:
            continue
        raw = read_untrusted(path, owner, limit=4 * sb.SKILL_MAX_BYTES)  # skill shares; others capped below
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        if owner not in admins or raw is None or not (rid.isascii() and rid.isalnum() and len(rid) <= 64):
            if owner not in admins:
                sb.log_event("admin_drop_refused", None, uid=owner)
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            req = None
        user = admins[owner]
        if isinstance(req, dict) and req.get("action") in ("share-skill", "unshare-skill"):
            try:
                res = share_skill(req, user)
            except (ValueError, TypeError, OSError, RuntimeError) as e:
                res = {"ok": False, "error": f"could not share the skill: {e}"}
        elif len(raw) <= (BACKUP_REQ_MAX if isinstance(req, dict) and req.get("action") == "backup" else 4096) \
                and isinstance(req, dict) and req.get("action") in FRIENDS_ACTIONS:
            try:
                res = friends_action(cfg, user, req)
            except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as e:
                res = {"ok": False, "error": f"that didn't work: {e}"}
        elif len(raw) > 4096 or not isinstance(req, dict) or req.get("action") != "invite":
            res = {"ok": False, "error": "unknown request"}
        elif sb.public_url(cfg) and not req.get("tailscale") and req.get("create", True):
            try:
                res = invite_account(cfg, req.get("days"), str(req.get("note") or ""), by=user,
                                     email=str(req.get("email") or "")[:300] or None,
                                     username=str(req.get("username") or "")[:32] or None)
            except InviteError as e:
                res = {"ok": False, "error": str(e)}
            except (ValueError, TypeError, OSError) as e:
                res = {"ok": False, "error": f"could not create the invite: {e}"}
        elif sb.public_url(cfg) and not req.get("tailscale"):
            try:
                text, h, exp = public_invite(cfg, req.get("days"), str(req.get("note") or ""), by=user,
                                             email=str(req.get("email") or "")[:300] or None)
                link = next((ln.strip() for ln in text.splitlines() if "/i/" in ln), "")
                res = {"ok": True, "message": text, "username": None, "link": link, "id": h[:12],
                       "email": str(req.get("email") or "").strip().lower() or None, "expires": exp}
            except InviteError as e:
                res = {"ok": False, "error": str(e)}
            except (ValueError, TypeError, OSError) as e:
                res = {"ok": False, "error": f"could not create the invite: {e}"}
        else:
            res = {"ok": True, "message": tailscale_invite(cfg), "username": None, "link": "", "id": "",
                   "email": None, "expires": None,
                   "note": "PUBLIC_URL is not set, so this is the Tailscale invite (each friend needs a share)"
                           + ("; " + TAILSCALE_NOTE if req.get("create", True) and not sb.public_url(cfg) else "")
                           + "."}
        sb.write_json(os.path.join(sb.ADMIN_REPLIES, f"{rid}.json"), res, mode=0o600, owner=(owner, 0))
    for path in glob.glob(os.path.join(sb.ADMIN_REPLIES, "*.json")):
        try:
            if time.time() - os.lstat(path).st_mtime > 600:
                os.unlink(path)
        except FileNotFoundError:
            pass


def shared_handle(cfg, user, req):
    """sbshared.handle, with every failure turned into a reply (one bad request never wedges the path unit)."""
    try:
        if str(req.get("action", "")).startswith("team-"):  # team mode (box team): same drop box, same identity
            return sbteam.handle(cfg, user, req)
        return sbshared.handle(cfg, user, req)
    except KeyError as e:
        return {"ok": False, "error": f"shared servers aren't set up on this machine yet ({e} is missing); "
                                      "ask the owner to re-run install.sh"}
    except Exception as e:  # noqa: BLE001
        print(f"shared request {req.get('action')!r}: {e!r}", file=sys.stderr)
        return {"ok": False, "error": "internal error; ask the owner"}


def process_shared_drop(cfg):
    """`box shared` requests: same pattern as process_admin_drop. The file's owner is the identity, and
    only active friends and ADMIN_USERS get an answer (shared-replies/<id>.json, readable only by them)."""
    _secure_dir(sb.SHARED_DROP, 0o1733)
    _secure_dir(sb.SHARED_REPLIES, 0o711)
    allowed = shared_uids(cfg)
    owner = sb.owner_account(cfg)
    boosters = dict(allowed)  # `box boost` from any account, the owner included
    if owner:
        boosters[owner.pw_uid] = owner.pw_name
    for path in drop_entries(sb.SHARED_DROP):
        rid = os.path.basename(path)[:-5]
        try:
            owner = os.lstat(path).st_uid
        except FileNotFoundError:
            continue
        raw = read_untrusted(path, owner, limit=16 << 10)
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        if owner not in boosters or raw is None or not (rid.isascii() and rid.isalnum() and len(rid) <= 64):
            if owner not in boosters:
                sb.log_event("shared_drop_refused", None, uid=owner)
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            req = None
        if isinstance(req, dict) and req.get("action") == "boost":
            res = handle_boost(cfg, boosters[owner], req)
        elif isinstance(req, dict) and req.get("action") == "msg":
            res = handle_msg(boosters[owner], req, set(boosters.values()))
        elif isinstance(req, dict) and req.get("action") == "msg-seen":
            res = sbmsg.mark_seen(boosters[owner], req.get("ids"))
        elif isinstance(req, dict) and req.get("action") == "msg-done":  # done/archive marks, for Telegram
            res = sbmsg.mark_done(boosters[owner], req.get("ids") if isinstance(req.get("ids"), list) else [],
                                  done=req.get("done") is not False)
        elif isinstance(req, dict) and req.get("action") == "presence":
            res = handle_presence(boosters[owner], req)
        elif isinstance(req, dict) and req.get("action") == "telegram" \
                and req.get("op") in ("status", "link", "unlink", "notify", "test", "pin-reset"):
            res = handle_telegram(cfg, boosters[owner], req)  # `box telegram`: the Account tab's Telegram row
        elif isinstance(req, dict) and req.get("action") == "t3-team" and owner in allowed:
            try:  # `box teammates`: the Account tab's "Let a teammate's agents work in your T3"
                res = (handle_team(allowed[owner], pwd.getpwnam(allowed[owner]), req)
                       if allowed[owner] in sb.friend_users() else
                       {"ok": False, "error": "teammates' agents work in friend accounts' T3. This account's T3 isn't "
                                              "run by treehouse (the dashboard doesn't offer it here either)."})
            except (KeyError, OSError, subprocess.SubprocessError) as e:
                res = {"ok": False, "error": f"that didn't work: {e}"}
        elif isinstance(req, dict) and owner in allowed:
            res = shared_handle(cfg, allowed[owner], req)
        else:
            res = {"ok": False, "error": "unknown request"}
        sb.write_json(os.path.join(sb.SHARED_REPLIES, f"{rid}.json"), res, mode=0o600, owner=(owner, 0))
    for path in glob.glob(os.path.join(sb.SHARED_REPLIES, "*.json")):
        try:
            if time.time() - os.lstat(path).st_mtime > 600:
                os.unlink(path)
        except FileNotFoundError:
            pass


def process_drops(cfg):
    for fn in (process_admin_drop, process_shared_drop):
        try:
            fn(cfg)
        except Exception as e:  # noqa: BLE001 - never block joins
            print(f"{fn.__name__}: {e!r}", file=sys.stderr)


def process_spool(cfg):
    svc = pwd.getpwnam(cfg["SERVICE_USER"])
    process_drops(cfg)

    def answer(rid, fn, req):
        try:
            result = fn(cfg, rid, req)
        except Exception as e:  # one bad request must not wedge the path unit
            print(f"request {rid}: {e!r}", file=sys.stderr)
            import sbcrash
            sbcrash.note("sharedbox-admin", e, f"request {str(req.get('action') or 'join')[:40]}")
            result = {"ok": False, "error": "internal error; ask the owner"}
        sb.write_json(os.path.join(sb.SPOOL, f"res-{rid}.json"), result, mode=0o640,
                      owner=(0, svc.pw_gid))

    # joins run one at a time (registry, uids); portal actions (logins, T3) can take a while,
    # so they run in parallel, and we keep picking up new requests until everything is done
    with ThreadPoolExecutor(max_workers=8) as pool:
        running = set()
        while True:
            paths = drop_entries(sb.SPOOL, "req-*.json")
            running = {f for f in running if not f.done()}
            if glob.glob(os.path.join(sb.ADMIN_DROP, "*.json")) or glob.glob(os.path.join(sb.SHARED_DROP, "*.json")):
                process_drops(cfg)
            if not paths and not running:
                break
            for path in paths:
                rid = os.path.basename(path)[4:-5]
                raw = read_untrusted(path, svc.pw_uid, limit=2 << 20)  # a GitHub message is up to 1 MiB
                try:
                    os.unlink(path)  # unlink never follows symlinks
                except FileNotFoundError:
                    continue
                if not (rid.isascii() and rid.isalnum() and len(rid) <= 64) or raw is None:
                    continue
                try:
                    req = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(req, dict):
                    continue
                if req.get("action", "join") == "join":
                    answer(rid, handle_join, req)
                elif req.get("action") == "owner-pair":
                    running.add(pool.submit(answer, rid, handle_owner_pair, req))
                elif req.get("action") == "gh-hook":
                    running.add(pool.submit(answer, rid, handle_gh_hook, req))
                elif req.get("action") == "peer-join":  # a new machine with a code (lib/sbadminjoin.py)
                    running.add(pool.submit(answer, rid, handle_peer_join, req))
                elif req.get("action") == "peer-power":  # another machine's root, signed (lib/sbpower.py)
                    running.add(pool.submit(answer, rid, handle_peer_power, req))
                else:
                    running.add(pool.submit(answer, rid, handle_portal, req))
            time.sleep(0.2)
    gate_prune()
    # results nobody collected
    for path in glob.glob(os.path.join(sb.SPOOL, "res-*.json")):
        try:
            if time.time() - os.lstat(path).st_mtime > 3600:
                os.unlink(path)
        except FileNotFoundError:
            pass


def handle_join(cfg, rid, req):
    if sb.solo(cfg):
        return {"ok": False, "error": "this machine is for one person only (solo mode): no signups"}
    if req.get("invite") is not None:
        return handle_invite_join(cfg, rid, req)
    ip = str(req.get("ip", ""))
    who = sb.person_whois(cfg, ip) if ip else None
    # re-verify identity ourselves rather than trusting the web process
    if not who or who["id"] != str(req.get("ts_id")):
        return {"ok": False, "error": "could not verify your Tailscale identity"}
    if ip == sb.tailscale_ip4():
        return {"ok": False, "error": "requests from the machine itself are not allowed"}
    mode = cfg["JOIN_MODE"]
    if mode != "open":
        return {"ok": False, "error": "signups are closed"}
    name = str(req.get("username", ""))
    err = sb.validate_username(name, cfg)
    key, kerr = "", None
    if str(req.get("key", "")).strip():
        key, kerr = sb.validate_pubkey(str(req.get("key", "")))
    # every account has an email: it's the login on the public site (Cloudflare Access) and where notices go
    email, eerr = sb.validate_email(str(req.get("email", ""))[:300])
    email = (email or "").lower()
    if not eerr and not email:
        eerr = "please give your email"
    if not eerr and sb.email_taken(email):
        eerr = "that email already has an account here"
    if not eerr and email in sb.owner_emails(cfg):
        eerr = "that email belongs to the owner of this machine"
    if err or kerr or eerr:
        return {"ok": False, "error": err or kerr or eerr}
    rec, err = create_joined(cfg, name, key, who["login"], who["id"], who["node"], email)
    if err:
        return {"ok": False, "error": err}
    lo, hi = sb.port_range(cfg, rec["uid"])
    return {"ok": True, "username": name, "ports": [lo, hi]}


def create_joined(cfg, name, key, login, ts_id, node, email):
    """A verified Tailscale self-signup: the account, with its email allowed through Cloudflare
    Access when the machine uses it, so the friend can also come in from the public site."""
    if email and cf_mode(cfg):
        err = cf_access(cfg, add=[email], quiet=True)
        if err:
            return None, f"couldn't allow {email} in Cloudflare Access: {err}"
    rec, err = create_user(cfg, name, key, login, ts_id, node, email=email or None)
    if err and email and cf_mode(cfg):
        cf_access(cfg, remove=[email], quiet=True)
    return rec, err


def handle_invite_join(cfg, rid, req):
    """Signup through a public invite link. The invite is re-verified here, not trusted from the web."""
    if not cf_mode(cfg):
        return {"ok": False, "error": "public signups are turned off; ask your friend"}
    email = cf_email(cfg, req.get("cf_jwt"))
    if not email:
        return {"ok": False, "error": "your Cloudflare login couldn't be verified; reload the page"}
    tok = str(req.get("invite", ""))
    with account_lock():
        inv, _ = sb.gate_lookup("invites", tok)
        if not inv:
            return {"ok": False, "bad_invite": True,
                    "error": "this invite link was already used or has expired; ask your friend for a new one"}
        if str(inv.get("email") or "").lower() != email or email in sb.owner_emails(cfg):
            return {"ok": False, "error": "this invite was made for a different email address"}
        if sb.email_taken(email):
            return {"ok": False, "already_joined": True,
                    "error": "that email already has an account here; open the start page"}
        try:
            name = str(req.get("username") or "") or auto_username(cfg, email, inv.get("note"))
        except InviteError as exc:
            return {"ok": False, "error": str(exc)}
        err = sb.validate_username(name, cfg)
        if err:
            return {"ok": False, "error": err}
        # The invitation approves this join. create_user still checks capacity, role and account freezes.
        rec, err = create_user(cfg, name, "", login="cloudflare", email=email)
        if err:
            return {"ok": False, "error": err}
        gate_consume("invites", tok)  # a failed creation can be retried
    sb.log_event("invite_used", name, invite=inv["hash"][:12], note=inv.get("note", ""))
    lo, hi = sb.port_range(cfg, rec["uid"])
    return {"ok": True, "username": name, "ports": [lo, hi]}


def gh_hook_accounts(cfg, repo):
    """pwd entries of the accounts here (friends and the owner) whose chosen skills repo is `repo`."""
    import sbskillsrepo
    names = set(sb.registry()["users"])
    own = sb.owner_account(cfg)
    if own:
        names.add(own.pw_name)
    out = []
    for name in sorted(names):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        raw = read_untrusted(os.path.join(pw.pw_dir, sbskillsrepo.CONF_REL), pw.pw_uid, limit=4096)
        try:
            chosen = json.loads(raw or "{}").get("repo")
        except (ValueError, AttributeError):
            continue
        if isinstance(chosen, str) and chosen.lower() == repo.lower():
            out.append(pw)
    return out


def handle_gh_hook(cfg, rid, req):
    """GitHub's push (or ping) for someone's skills repo: sharedbox-gate -> sharedbox-web -> here. Root never
    holds the secret: each account that chose this repo checks GitHub's signature itself with its own secret
    (`box _portal skills-repo-hook --check`). When one says it's good, the pull (and the nudge to that person's
    other machines and laptop) runs in the background as that account, so GitHub gets its answer in time."""
    import sbskillsrepo
    body, sig, event = req.get("body"), req.get("sig"), req.get("event")
    if not (isinstance(body, str) and isinstance(sig, str) and event in ("push", "ping")):
        return {"ok": False, "error": "bad request"}
    repo = sbskillsrepo.hook_repo(body)
    if not repo:
        return {"ok": False, "error": "not a repo"}
    msg = json.dumps({"event": event, "sig": sig, "body": body})
    good = [pw for pw in gh_hook_accounts(cfg, repo)
            if box_portal(pw, ["skills-repo-hook", "check"], input_text=msg).get("ok")]
    if not good:
        return {"ok": False, "error": "bad signature"}
    for pw in good:
        threading.Thread(target=box_portal, args=(pw, ["skills-repo-hook", "pull"], msg), daemon=False).start()
    sb.log_event("skills_hook", None, repo=repo, event=event, accounts=len(good))
    return {"ok": True, "message": f"pulling {repo} for {len(good)} account(s)"}


def cmd_shared(cfg, a):
    """Root's own `box shared` (logged as done by root)."""
    err = sbshared.parse_tail(a)
    if err:
        die(err)
    if a.action == "ls":
        for s in sbshared.list_servers(cfg):
            print(f"{s['name']:<20} {s['state']:<10} port {s['port']}  {' '.join(s['cmd'])}  "
                  f"(by {s['created_by']}, last change {s['updated_by']})")
        return
    if not a.name:
        die(f"usage: sharedbox-admin shared {a.action} NAME")
    req = {"action": a.action, "name": a.name, "cmd": a.cmd, "port": a.port, "lines": a.lines,
           "desc": getattr(a, "desc", None)}
    if a.action == "describe":
        req.update(desc=" ".join(w for w in a.cmd or [] if w != "--json") or getattr(a, "desc", None), cmd=None)
    res = shared_handle(dict(cfg, ADMIN_USERS=",".join(sb.admin_users(cfg) + ["root"])), "root", req)
    if not res.get("ok"):
        die(res.get("error", "failed"))
    print("\n".join(res["lines"]) if "lines" in res else res["message"])


def handle_peer_power(cfg, rid, req):
    """A signed request from root on another machine, POSTed to this machine's sharedbox-web (which only passes
    it on; the signature, not the web process, is what's trusted)."""
    boxes = sb.boxes(cfg)
    me = fed_me(cfg)
    w = req.get("wire")
    doc = None
    try:
        frm = json.loads((w or {}).get("doc") or "{}").get("from") if isinstance(w, dict) else None
    except (ValueError, AttributeError):
        frm = None
    if frm not in boxes or not os.path.exists(FED_SIGNERS):
        return {"ok": False, "refused": True, "error": "not from one of the other machines"}
    doc, why = sbfed.unwire(w, FED_SIGNERS, frm, sbpower.NAMESPACE)
    if doc is None:
        return {"ok": False, "refused": True, "error": why}
    now = time.time()
    with power_lock(POWER_NONCES):
        seen = sbpower.prune_nonces(sb.read_json(POWER_NONCES, {}) or {}, now)
        ok, why = sbpower.check_request(doc, me, boxes, now, seen, str(req.get("ip") or ""))
        if not ok:
            return {"ok": False, "refused": True, "error": why}
        seen[doc["nonce"]] = int(now)
        sb.write_json(POWER_NONCES, seen, mode=0o600)
    by = f"{doc.get('by') or 'the owner'} on {frm}"
    op, args = doc["op"], doc["args"]
    if op == "status":
        return power_status_here(cfg)
    if op == "off":
        return power_off_here(cfg, by, asker=frm)
    if op == "wake":
        return power_wake_here(cfg, args)
    if op == "main-check":
        return main_check_here(cfg)
    if op == "take-main":
        return fed_take_main(cfg, frm, args, by)
    if op == "record":
        return record_here()
    if op == "sync":
        return sync_here()
    if op == "unlinked":
        return unlinked_here(cfg, frm, by)
    if op == "backup":
        return backup_peer(cfg, me, frm, args, by)
    if op == "hold":
        box = str(args.get("box") or "")
        if box != frm and box not in boxes:
            return {"ok": False, "error": "unknown machine"}
        try:
            at = float(args.get("at") or now)
        except (TypeError, ValueError):
            at = now
        power_note_hold(box, min(at, now), by)
        return {"ok": True}
    if op in ("restart", "alert", "recovery-status", "maintenance", "standby"):  # remote recovery: restarts one at a time,
        # alerts relayed, planned-maintenance marks
        try:
            r = subprocess.run([os.path.join(sb.LIB_DIR, "sharedbox-recovery"), "peer-op"], capture_output=True,
                               text=True, timeout=120, input=json.dumps({"op": op, "from": frm, "args": args}))
            got = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
            return got if isinstance(got, dict) else {"ok": False, "error": "a strange answer"}
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "error": f"recovery: {type(e).__name__}"}
    return {"ok": False, "error": "unknown request"}
