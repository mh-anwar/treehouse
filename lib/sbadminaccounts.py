"""Friends' accounts: making, limiting, suspending and removing them."""

import contextlib
import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time

import sbcommon as sb
import sbfed
import sbshared
from sbadmincore import (
    MANAGED_PROPS, SYSTEMD_DIR, _secure_dir, account_changes_paused, account_lock, accounts_locked, as_user,
    box_portal, daemon_reload, die, gate_delete, next_uid, remove_dropins, require_friend, run, save_registry,
    t3_https, write_dropins)
from sbadminpublic import cf_access, cf_mode


@accounts_locked
def create_user(cfg, name, key, login=None, ts_id=None, node=None, email=None):
    """Create a friend account. Returns (record, error)."""
    err = sb.validate_username(name, cfg) or account_changes_paused()
    if err:
        return None, err
    if sbfed.role(cfg) == "secondary":
        return None, "this is a secondary box: accounts are made on the primary and copied here within minutes"
    if (key or "").strip():  # optional: most friends only use the web UI and never SSH in
        key, err = sb.validate_pubkey(key)
        if err:
            return None, err
    else:
        key = ""
    if email and email.strip().lower() in sb.owner_emails(cfg):
        # an account with the owner email would get the owner sign-in on the public site (friend accounts are looked
        # up first): never, on any path (a typed email on the Tailscale join page isn't verified)
        return None, "that email belongs to the owner of this machine"
    reg = sb.registry()
    if ts_id and any(r.get("ts_id") == ts_id for r in reg["users"].values()):
        return None, "this Tailscale account already has a user on this machine"
    if len(reg["users"]) >= sb.cfg_int(cfg, "MAX_USERS"):
        return None, "the machine is full (MAX_USERS reached) — ask the admin"

    uid = next_uid(cfg, reg)
    gecos = f"sharedbox {login or ''}".strip()
    run(["useradd", "--create-home", "--uid", str(uid), "--user-group",
         "--groups", cfg["FRIENDS_GROUP"], "--shell", sb.bash_path(),
         "--comment", gecos, "-K", "HOME_MODE=0700", name])
    run(["usermod", "-p", "*", name])  # no password; key-only login
    add_to_shared(cfg, name)  # before their user manager starts, so their sessions have the group
    pw = pwd.getpwnam(name)
    lo, hi = sb.port_range(cfg, uid)

    # home layout + key, written as the user
    r = as_user(pw, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_init-home"],
                 input_text=key + "\n")
    if r.returncode != 0:
        run(["userdel", "-r", name], check=False)
        return None, "failed to initialise home: " + (r.stderr or r.stdout)[-500:]

    rec = {"login": login, "ts_id": ts_id, "node": node, "created": int(time.time()),
           "status": "active", "limits": {}, "uid": uid}
    if email:
        rec["email"] = email
    reg["users"][name] = rec
    reg["last_uid"] = max(uid, int(reg.get("last_uid") or 0))
    save_registry(reg)

    write_dropins(cfg, name, rec, uid)
    daemon_reload()
    run(["loginctl", "enable-linger", name], check=False)
    # last step: grant ssh access
    run(["gpasswd", "-a", name, cfg["SSH_GROUP"]], stdout=subprocess.DEVNULL)
    # start their T3 Code now (first start downloads it), so the join page's button is quick
    run(["systemctl", "start", f"user@{uid}.service"], check=False)
    box_portal(pw, ["t3-start"])
    t3_https()
    sb.log_event("user_created", name, login=login, ports=f"{lo}-{hi}")
    return rec, None


def add_to_shared(cfg, name):
    """Friends and admins share SHARED_GROUP (group-owned servers). No-op until install.sh made it."""
    try:
        grp.getgrnam(cfg["SHARED_GROUP"])
    except KeyError:
        return
    run(["gpasswd", "-a", name, cfg["SHARED_GROUP"]], check=False, stdout=subprocess.DEVNULL)
    add_to_kvm(cfg, name)


def add_to_kvm(cfg, name):
    """VMs (QEMU) need rw /dev/kvm (root:kvm 0660), else they run in software emulation, 5-10x slower.
    sharedbox-tune apply does the same for every account at install and boot; this covers new accounts."""
    if str(cfg.get("TUNE_KVM", "auto")).strip().lower() in ("0", "no", "off") or not os.path.exists("/dev/kvm"):
        return
    try:
        grp.getgrnam("kvm")
    except KeyError:
        return
    run(["gpasswd", "-a", name, "kvm"], check=False, stdout=subprocess.DEVNULL)


def handle_boost(cfg, name, req):
    """Spool/drop act "boost", from older pages and agents. Boosts are gone (memory limits are dynamic), so this
    only explains. Answer: {"ok": True, "until": 0, "message": str}."""
    lim = sb.user_limits(cfg, (sb.friend_users().get(name) or None))
    return {"ok": True, "until": 0, "message": (
        f"Boosts aren't needed any more: every account may use up to {sb.human(sb.parse_size(lim['MEMORY_MAX']))} of "
        f"memory while nobody else needs it, with {lim.get('MEMORY_LOW') or 'an equal share'} guaranteed.")}


def cmd_access(cfg, a):
    import sbcloudflare
    if not cf_mode(cfg):
        die("PUBLIC_MODE isn't cloudflare; see: sharedbox-admin cloudflare setup")
    try:
        if a.what == "list":
            res = access_list(cfg)
            for r in res["emails"]:
                print(f"{sb.printable(r['email']):<40} {r['who']}")
            print(f"\n{res['used']} allowed (limit {res['limit']}). remove: sharedbox-admin access remove EMAIL")
            return
        if a.what == "add":
            print(access_add(cfg, a.email, a.user)["message"])
            return
        c = sbcloudflare.client(cfg)
        email, err = sb.validate_email(a.email or "")
        if err or not email:
            die(err or "give an email address")
        email = email.lower()
        if email in sb.owner_emails(cfg):
            die(f"{email} is in CF_OWNER_EMAILS; the owner is never removed")
        sbcloudflare.update_policy(cfg, c, remove=[email])
        n = gate_delete("invites", lambda h, r: str(r.get("email") or "").lower() == email)
        print(f"removed {email} from Cloudflare Access" + (f"; revoked {n} open invite(s)" if n else ""))
        taken = sb.email_taken(email)
        if taken:
            print(f"note: the account {taken} still exists (sharedbox-admin suspend/remove {taken})")
        sb.log_event("cf_access", None, what="remove", email=email)
    except sbcloudflare.CFError as e:
        die(str(e))
    except FriendError as e:
        die(str(e))


# ---------- owner self-serve: `box friends` (admin drop) and the sharedbox-admin commands share these ----------

# Each returns a dict (or raises FriendError with a message for the owner) and never weakens a check:
# the owner accounts (ADMIN_USERS, OWNER_T3_USER, root) are never removed or suspended from here,
# emails are validated, and the Cloudflare allow list stays under CF_SEAT_LIMIT (sbcloudflare.update_policy).

class FriendError(Exception):
    pass


def friend_record(cfg, name, changing=True, lockout=False):
    """(registry, record) of a friend account, refusing anything that is one of the owner accounts, and any
    change while a hand-over waits: the new main machine has a copy from before it, and this machine follows that
    copy afterwards (a suspend or removal made here now would be undone)."""
    name = str(name or "").strip()
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", name):
        raise FriendError(f"{sb.printable(name)[:40]!r} isn't a username")
    owner = sb.owner_account(cfg)
    if name == "root" or name in sb.admin_users(cfg) or (owner and owner.pw_name == name):
        raise FriendError(f"{name} is one of the owner accounts; those can't be changed from here")
    if changing and account_changes_paused():
        raise FriendError(account_changes_paused(lockout))
    reg = sb.registry()
    rec = reg["users"].get(name)
    if not isinstance(rec, dict):
        raise FriendError(f"{name} is not a friend account on this machine (see: box friends)")
    lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
    if not lo <= int(rec.get("uid") or 0) <= hi:
        raise FriendError(f"{name} isn't in the friends' uid range; refusing")
    return reg, rec


@accounts_locked
def friend_suspend(cfg, name, by="root"):
    reg, rec = friend_record(cfg, name, lockout=True)
    run(["gpasswd", "-d", name, cfg["SSH_GROUP"]], check=False, stdout=subprocess.DEVNULL)
    # no more editing shared servers' code either (the servers themselves keep running)
    run(["gpasswd", "-d", name, cfg["SHARED_GROUP"]], check=False, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    # an expired account fails PAM's account phase, so cron/at stop starting jobs for it too
    run(["usermod", "--expiredate", "1", name], check=False)
    stop_everything(name)
    rec["status"] = "suspended"
    save_registry(reg)
    import sbtelegram
    sbtelegram.revoke_account(sb, name)
    warnings = []
    if rec.get("email"):
        err = cf_access(cfg, remove=[rec["email"]])  # Cloudflare stops letting them in, too
        if err:
            warnings.append(f"Cloudflare Access not updated: {err}")
    sb.log_event("user_suspended", name, by=by)
    return {"ok": True, "username": name, "status": "suspended", "warnings": warnings,
            "message": f"suspended {name}: ssh access removed, processes stopped, files kept"}


@accounts_locked
def friend_resume(cfg, name, by="root"):
    reg, rec = friend_record(cfg, name)
    run(["usermod", "--expiredate", "", name], check=False)
    run(["loginctl", "enable-linger", name], check=False)
    run(["gpasswd", "-a", name, cfg["SSH_GROUP"]], stdout=subprocess.DEVNULL)
    add_to_shared(cfg, name)
    rec["status"] = "active"
    save_registry(reg)
    warnings = []
    if rec.get("email"):
        err = cf_access(cfg, add=[rec["email"]])
        if err:
            warnings.append(f"Cloudflare Access not updated: {err}")
    sb.log_event("user_resumed", name, by=by)
    return {"ok": True, "username": name, "status": "active", "warnings": warnings, "message": f"resumed {name}"}


def friend_remove(cfg, name, archive=False, by="root"):
    """Stop the account, copy its home (archive), delete it. The copy can take minutes, so it runs outside the account
    lock (sign-ups and other changes go on meanwhile); the deletion runs under it, after checking again that no
    hand-over started meanwhile: a package made during the copy still has the account, and the new main machine
    would bring it back."""
    reg, rec = friend_record(cfg, name, lockout=True)
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        raise FriendError(f"{name} is in the registry but has no Linux account; fix it by hand") from None
    if pw.pw_uid != rec.get("uid"):
        raise FriendError(f"{name}'s uid doesn't match the registry; refusing")
    run(["gpasswd", "-d", name, cfg["SSH_GROUP"]], check=False, stdout=subprocess.DEVNULL)
    stop_everything(name)
    out, warnings = None, []
    if archive:
        dest = os.path.join(sb.STATE_DIR, "archive")
        os.makedirs(dest, mode=0o700, exist_ok=True)
        out = os.path.join(dest, f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz")
        t = run(["tar", "--one-file-system", "-czf", out, "-C", os.path.dirname(pw.pw_dir),
                 os.path.basename(pw.pw_dir)], check=False, capture_output=True, text=True)
        if t.returncode > 1:  # 1 = a file changed while it was read: the copy is still made; 2 = it failed
            try:
                os.unlink(out)
            except OSError:
                pass
            if rec.get("status", "active") == "active":  # a suspended one stays out
                run(["gpasswd", "-a", name, cfg["SSH_GROUP"]], check=False, stdout=subprocess.DEVNULL)
            raise FriendError(f"The copy of {name}'s files could not be made ({t.stderr.strip()[-200:]}), so "
                              f"{name} was not removed. Their sessions were stopped; nothing was deleted.")
    with account_lock():
        return _friend_delete(cfg, name, rec, pw, out, warnings, by)


def _friend_delete(cfg, name, rec, pw, out, warnings, by):
    """friend_remove after the copy, under the account lock."""
    if account_changes_paused():
        if out:
            with contextlib.suppress(OSError):
                os.unlink(out)
        if rec.get("status", "active") == "active":  # a suspended one stays out
            run(["gpasswd", "-a", name, cfg["SSH_GROUP"]], check=False, stdout=subprocess.DEVNULL)
        raise FriendError(f"{name} was not removed: " + account_changes_paused(True) + " Their sessions were stopped; "
                          "nothing was deleted.")
    if shutil.which("crontab"):  # NixOS has none unless cron is turned on
        run(["crontab", "-r", "-u", name], check=False, stderr=subprocess.DEVNULL)
    kill_stragglers(name)
    import sbtelegram
    sbtelegram.revoke_account(sb, name, remove=True)
    r = run(["userdel", "-r", name], check=False, capture_output=True, text=True)
    if r.returncode != 0:
        try:
            pwd.getpwnam(name)
        except KeyError:  # account is gone, only the home/mail cleanup failed (e.g. exit 12)
            warnings.append(f"userdel: {r.stderr.strip()}; check {pw.pw_dir}")
        else:
            raise FriendError(f"userdel failed ({r.returncode}): {r.stderr.strip()}; "
                              "registry and limits left as they were")
    remove_dropins(pw.pw_uid)
    daemon_reload()
    if rec.get("email"):
        err = cf_access(cfg, remove=[rec["email"]])
        if err:
            warnings.append(f"Cloudflare Access not updated: {err}")
    reg = sb.registry()  # re-read: stop/kill took a while
    reg["users"].pop(name, None)
    reg["last_uid"] = max(pw.pw_uid, int(reg.get("last_uid") or 0))   # never given out again (next_uid)
    save_registry(reg)
    sb.log_event("user_removed", name, by=by, archive=out)
    return {"ok": True, "username": name, "archive": out, "warnings": warnings,
            "message": f"removed {name}" + (f" (home archived to {out})" if out else "")}


def access_list(cfg):
    import sbcloudflare
    if not cf_mode(cfg):
        raise FriendError("this machine doesn't use Cloudflare Access, so there's no allow list")
    try:
        emails = sbcloudflare.policy_emails(sbcloudflare.get_policy(cfg, sbcloudflare.client(cfg)))
    except sbcloudflare.CFError as e:
        raise FriendError(f"couldn't read the Cloudflare allow list: {e}") from None
    reg = sb.registry()
    inv = {}
    for _, r in sb.gate_records("invites"):
        if r.get("email"):
            inv[str(r["email"]).lower()] = "invited" + (" (expired)" if float(r.get("expires", 0)) < time.time() else "")
    owners = sb.owner_emails(cfg)
    rows = []
    for e in emails:
        acct = sb.email_taken(e)
        who = ("owner" if e in owners else
               f"account {acct} ({reg['users'][acct].get('status', 'active')})" if acct else
               inv.get(e, "no account, no open invite"))
        rows.append({"email": e, "who": who, "account": acct, "owner": e in owners})
    return {"ok": True, "emails": rows, "used": len(emails), "limit": sb.cfg_int(cfg, "CF_SEAT_LIMIT")}


@accounts_locked
def access_add(cfg, email, user=None, by="root"):
    """Allow EMAIL through Cloudflare Access, and with `user` link it to that friend account (they log in as it)."""
    import sbcloudflare
    if not cf_mode(cfg):
        raise FriendError("This machine has no public site, so there are no email sign-ins to change. Friends sign in over Tailscale.")
    email, err = sb.validate_email(email or "")
    if err or not email:
        raise FriendError(err or "give an email address")
    email = email.lower()
    if user:
        friend_record(cfg, user)
        if email in sb.owner_emails(cfg):
            raise FriendError(f"{email} is one of the owner emails, so it can't sign in as a friend.")
        other = sb.email_taken(email)
        if other and other != user:
            raise FriendError(f"{email} already belongs to {other}")
    try:
        sbcloudflare.update_policy(cfg, sbcloudflare.client(cfg), add=[email])
    except sbcloudflare.CFError as e:
        raise FriendError(f"couldn't allow {email} in Cloudflare Access: {e}") from None
    if user:
        reg, rec = friend_record(cfg, user)
        rec["email"] = email
        save_registry(reg)
    sb.log_event("cf_access", user, what="add", email=email, by=by)
    return {"ok": True, "email": email, "username": user or None,
            "message": f"allowed {email} in Cloudflare Access" + (f"; it logs in as {user}" if user else "")}


def cmd_list(cfg, a):
    users = sb.friend_users()
    usage = (sb.read_json(sb.USAGE, {}) or {}).get("users", {})
    print(f"{'USER':<16}{'UID':<6}{'STATUS':<11}{'DISK':>20}  {'PORTS':<12} LOGIN")
    for name, r in sorted(users.items()):
        lo, hi = sb.port_range(cfg, r["uid"])
        disk = sb.disk_usage_text(usage.get(name) or {}, sb.human)
        print(f"{name:<16}{r['uid']:<6}{r.get('status', '?'):<11}{disk:>20}  "
              f"{lo}-{hi:<6} {sb.printable(r.get('login') or '')}")


def cmd_add(cfg, a):
    rec, err = create_user(cfg, a.user, a.key, a.login)
    if err:
        die(err)
    lo, hi = sb.port_range(cfg, rec["uid"])
    print(f"created {a.user} (uid {rec['uid']}, ports {lo}-{hi})")


@accounts_locked
def cmd_limits(cfg, a):
    reg, rec = require_friend(a.user)
    if not a.settings:
        print(json.dumps(sb.user_limits(cfg, rec), indent=2))
        return
    if account_changes_paused():
        die(account_changes_paused())
    allowed = set(MANAGED_PROPS) | {"DISK_BUDGET_GB"}
    for s in a.settings:
        k, _, v = s.partition("=")
        if k not in allowed:
            die(f"unknown limit {k}; allowed: {', '.join(sorted(allowed))}")
        if v in ("", "default"):
            rec["limits"].pop(k, None)
        else:
            rec["limits"][k] = v
    save_registry(reg)
    write_dropins(cfg, a.user, rec, pwd.getpwnam(a.user).pw_uid)
    daemon_reload()
    sb.log_event("limits_changed", a.user, limits=rec["limits"])
    print(json.dumps(sb.user_limits(cfg, rec), indent=2))


def kill_stragglers(name):
    """Processes outside the user's slice (cron/at sessions have no pam_systemd) survive a
    slice stop; kill everything the uid still runs. Repeat to catch forks in flight."""
    for _ in range(5):
        if run(["pkill", "-KILL", "-u", name], check=False).returncode == 1:  # 1 = none left
            return
        time.sleep(0.2)


def stop_everything(name):
    uid = pwd.getpwnam(name).pw_uid
    run(["loginctl", "disable-linger", name], check=False)
    run(["systemctl", "stop", f"user-{uid}.slice"], check=False)
    kill_stragglers(name)


def cmd_suspend(cfg, a):
    try:
        print(friend_suspend(cfg, a.user)["message"])
    except FriendError as e:
        die(str(e))


def cmd_resume(cfg, a):
    try:
        print(friend_resume(cfg, a.user)["message"])
    except FriendError as e:
        die(str(e))


def cmd_kill(cfg, a):
    require_friend(a.user)
    uid = pwd.getpwnam(a.user).pw_uid
    run(["systemctl", "stop", f"user-{uid}.slice"], check=False)
    kill_stragglers(a.user)
    if sb.registry()["users"][a.user].get("status") == "active":
        run(["systemctl", "start", f"user@{uid}.service"], check=False)  # bring their services back
    sb.log_event("user_killed", a.user)
    print(f"stopped all processes of {a.user}; their enabled services restart via linger")


def cmd_remove(cfg, a):
    try:
        res = friend_remove(cfg, a.user, a.archive)
    except FriendError as e:
        die(str(e))
    for w in res.get("warnings", []):
        print(f"warning: {w}", file=sys.stderr)
    if res.get("archive"):
        print(f"archived to {res['archive']}")
    print(res["message"])


def cmd_boost(cfg, a):
    res = sb.boost_start(cfg, a.user, a.why or "")
    if not res["ok"]:
        die(res["error"])
    print(f"{a.user}: RAM raised to {cfg['BOOST_MEMORY']} until {time.strftime('%a %H:%M', time.localtime(res['until']))}")


def write_user_slice(cfg):
    """All accounts together (user.slice). MemoryLow: the kernel only honours an account's MEMORY_LOW if its parent
    holds that much protection itself, so user.slice gets everything but the reserve to share out (in proportion
    when more people want their share than there is). MemoryMax: every account together stays below the machine minus
    MEMORY_RESERVE, so sshd, Tailscale and the website keep room however many people are busy. oomd watches the
    whole of user.slice too, so when the machine itself is short it picks among everyone's processes, not just
    inside the account that happens to be waiting."""
    total = sb.auto_memory_max(cfg)
    lines = ["# managed by sharedbox (MEMORY_RESERVE, OOM_PRESSURE_LIMIT): sharedbox-admin reapply", "[Slice]",
             f"MemoryLow={sb.user_slice_low(cfg)}", f"MemoryMax={total}"]
    if cfg.get("OOM_PRESSURE_LIMIT"):
        lines += ["ManagedOOMMemoryPressure=kill", f"ManagedOOMMemoryPressureLimit={cfg['OOM_PRESSURE_LIMIT']}"]
    d = os.path.join(SYSTEMD_DIR, "user.slice.d")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "60-sharedbox.conf"), "w") as f:
        f.write("\n".join(lines) + "\n")


def cmd_reapply(cfg, a):
    write_user_slice(cfg)
    for name, (uid, rec) in sorted(sb.limited_accounts(cfg).items()):
        write_dropins(cfg, name, rec, uid)
        print(f"rewrote limits for {name}")
    daemon_reload()
    cmd_shared_sync(cfg, a)


def cmd_shared_sync(cfg, a):
    """Shared servers: dirs, slice limits, group membership. Removing a friend leaves the servers alone."""
    try:
        members = sbshared.sync(cfg)
    except KeyError as e:
        print(f"shared servers: skipped, {e} is missing (install.sh creates SHARED_USER/SHARED_GROUP)",
              file=sys.stderr)
        return
    _secure_dir(sb.SHARED_DROP, 0o1733)
    _secure_dir(sb.SHARED_REPLIES, 0o711)
    print(f"shared servers: {len(sbshared.registry())} in {cfg['SHARED_DIR']}, "
          f"{cfg['SHARED_GROUP']} = {', '.join(members) or '(nobody yet)'}")


def set_comment(name, text):
    run(["usermod", "-c", text, name], check=False, capture_output=True)


def get_comment(name):
    try:
        return pwd.getpwnam(name).pw_gecos
    except KeyError:
        return None
