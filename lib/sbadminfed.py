"""The same accounts on every machine (lib/sbfed.py, docs/multibox.md): keys, trust, mirrored accounts, records."""

import grp
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time

import sbcommon as sb
import sbfed
import sbrecord
import sbrunning
from sbadmincore import (
    FED_KEY, FED_SIGNERS, accounts_locked, as_user, daemon_reload, die, fed_me, run, save_registry, write_dropins)
from sbadminpublic import public_tunnel
from sbadminaccounts import FriendError, add_to_shared, friend_resume, friend_suspend, set_comment
from sbadminpower import power_ask

FED_ROSTER = os.path.join(sb.STATE_DIR, sbfed.ROSTER_REL)
MACHINES_BOOK = os.path.join(sb.STATE_DIR, "fed", "machines.json")     # lib/sbadminjoin.py
FED_DRIFT = os.path.join(sb.STATE_DIR, "fed", "settings-drift.json")   # what fed-status and the health check show


def fed_init(cfg, a=None):
    """This machine's roster signing key, made once (root only)."""
    os.makedirs(sbfed.FED_ETC, mode=0o700, exist_ok=True)
    os.chmod(sbfed.FED_ETC, 0o700)
    if not os.path.exists(FED_KEY):
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"treehouse-roster@{socket.gethostname()}",
             "-f", FED_KEY])
    if not os.path.exists(FED_SIGNERS):
        sbfed.write_private(FED_SIGNERS, "")
    pub = os.path.join(sb.STATE_DIR, "fed", "box_key.pub")  # public half, for the peers' first-sync pinning
    os.makedirs(os.path.dirname(pub), mode=0o755, exist_ok=True)
    with open(FED_KEY + ".pub") as f:
        data = f.read()
    tmp = pub + ".tmp"
    with open(tmp, "w") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, pub)
    # the line for the other machines, when there is one: install.sh runs this under `set -e`, and a hostname that
    # isn't a valid machine name (over 31 characters, or with "_") must not stop the installer half way
    line = sbfed.signer_line(fed_me(cfg), data)
    if line and a is not None:
        print(line)
    elif a is not None:
        print(f"note: this machine's name ({fed_me(cfg)!r}) isn't a valid machine name for linking machines "
              "(lowercase letters, digits and -, at most 31 characters): set its name in BOXES before linking it",
              file=sys.stderr)


def fed_key(cfg, a=None):
    """The line to give the other machines (`sharedbox-admin fed-trust '<line>'` there)."""
    if not os.path.exists(FED_KEY + ".pub"):
        die("no signing key yet: sharedbox-admin fed-init")
    line = sbfed.signer_line(fed_me(cfg), open(FED_KEY + ".pub").read())
    if not line:
        die(f"this machine's name ({fed_me(cfg)!r}) isn't in BOXES or isn't a valid machine name (lowercase "
            "letters, digits and -, at most 31 characters): add it to BOXES under such a name")
    print(line)


def signers_keys():
    """{machine: public key} trusted here (allowed_signers)."""
    out = {}
    try:
        with open(FED_SIGNERS) as f:
            for ln in f:
                m = re.match(r"(\S+) .*?((?:ssh-|ecdsa-|sk-)\S+ [A-Za-z0-9+/=]+)", ln)
                if m and not ln.startswith("#"):
                    out[m[1]] = m[2]
    except OSError:
        pass
    return out


def signers_edit(add=None, drop=(), keep=None, fn=None):
    """Change allowed_signers, one writer at a time. add: {machine: key}, in place of what was trusted for that name; drop:
    names no longer trusted; keep: only these stay (before add); fn: any other rewrite of the text."""
    with sb.file_lock(FED_SIGNERS + ".lock", wait=60):
        try:
            with open(FED_SIGNERS) as f:
                old = f.read()
        except OSError:
            old = ""
        new = fn(old) if fn else old
        gone = set(drop) | set(add or {})
        rows = [ln for ln in new.splitlines() if ln.strip() and ln.split()[0] not in gone and (keep is None or ln.split()[0] in keep)]
        rows += [ln for ln in (sbfed.signer_line(n, k) for n, k in (add or {}).items()) if ln]
        new = "".join(ln + "\n" for ln in rows)
        if new != old:
            sbfed.write_private(FED_SIGNERS, new, mode=0o600)


def fed_trust(cfg, a):
    parts = (a.line or "").split(None, 1)
    m = re.search(r"((?:ssh-|ecdsa-|sk-)\S+ [A-Za-z0-9+/=]+)", a.line or "")
    line = sbfed.signer_line(parts[0] if parts else "", m.group(1) if m else "")
    if not line:
        die("expected the line `sharedbox-admin fed-key` prints on the other machine")
    name = line.split()[0]
    if name not in sb.boxes(cfg):
        die(f"{name} isn't in BOXES on this machine; add it first: box friends boxes \"NAME=IP ...\"")
    fed_init(cfg)
    signers_edit(add={name: m.group(1)})
    sb.log_event("fed_trust", None, box=name)
    print(f"trusting {name}'s roster")


def fed_autotrust(cfg, boxes, me, st):
    """First contact with a box listed in BOXES (root config) pins its signing key, fetched over Tailscale
    (WireGuard already authenticates which machine owns that IP). Pinned keys are never replaced automatically:
    a changed key is logged and needs `sharedbox-admin fed-trust` by hand."""
    have = {ln.split()[0] for ln in open(FED_SIGNERS).read().splitlines() if ln.strip()}
    if (sb.read_json(MACHINES_BOOK, {}) or {}).get("joined"):
        return  # this machine joined with a code: every key comes from the main machine's signed list (lib/sbadminjoin.py)
    for name, ip in boxes.items():
        if name == me or name in have:
            continue
        key = sbfed.fetch_key(ip, cfg["WEB_PORT"])
        line = sbfed.signer_line(name, key or "")
        if not line:
            continue  # not reachable yet or an older version: try again next sync
        signers_edit(add={name: key})
        sb.log_event("fed_trust", None, box=name, how="first contact")
        fed_log(st, f"trusting {name}'s roster (first contact, key {sbfed.key_id(key)[:60]}...)")


def fed_log(st, text):
    st["log"] = (st.get("log") or [])[-49:] + [f"{time.strftime('%Y-%m-%d %H:%M')} {text}"]
    print(text)


def user_json(pw, args, payload=None, timeout=120):
    """Run `box _fed-user ...` as the user; its one JSON line, or {"ok": False, "error": ...}."""
    try:
        r = as_user(pw, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_fed-user", *args],
                    input_text=json.dumps(payload or {}), timeout=timeout)
        return json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except (subprocess.TimeoutExpired, ValueError, OSError) as ex:
        return {"ok": False, "error": f"{type(ex).__name__}"}


def half_made(home_box, uids, registered):
    """Copies from `home_box` that a crash left between useradd and the registry: {name, "gid:N"} whose name, number and comment
    are the copy's own. Without this they'd count as someone else's account for ever."""
    out = set()
    for name, uid in uids.items():
        if name in registered:
            continue
        try:
            p = pwd.getpwnam(name)
            ours = p.pw_uid == uid and p.pw_gecos == f"sharedbox copy from {home_box}"
        except KeyError:
            p, ours = None, True
        try:
            group = grp.getgrgid(uid).gr_name == name
        except KeyError:
            group = False
        if ours and p:
            out.add(name)
        if ours and group:
            out.add(f"gid:{uid}")
    return out


def mirror_create(cfg, name, uid, home_box):
    """A copy of the primary's account: same name, uid = gid, groups, shell, limits, port block. No key yet
    (fed-sync writes the managed authorized_keys block next)."""
    lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
    if not lo <= uid <= hi:
        raise FriendError(f"uid {uid} outside the friends' range")
    half = half_made(home_box, {name: uid}, {})      # stopped between these steps before: go on from there
    if f"gid:{uid}" not in half:
        run(["groupadd", "--gid", str(uid), name])
    if name not in half:
        run(["useradd", "--create-home", "--uid", str(uid), "--gid", str(uid), "--groups", cfg["FRIENDS_GROUP"],
             "--shell", sb.bash_path(), "--comment", f"sharedbox copy from {home_box}", "-K", "HOME_MODE=0700", name])
    run(["usermod", "-p", "*", name])
    add_to_shared(cfg, name)
    pw = pwd.getpwnam(name)
    r = as_user(pw, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_init-home"], input_text="\n")
    if r.returncode != 0:
        run(["userdel", "-r", name], check=False)
        raise FriendError("failed to initialise home: " + (r.stderr or r.stdout)[-300:])
    reg = sb.registry()
    rec = {"created": int(time.time()), "status": "active", "limits": {}, "uid": uid, "home_box": home_box}
    reg["users"][name] = rec
    save_registry(reg)
    write_dropins(cfg, name, rec, uid)
    daemon_reload()
    run(["loginctl", "enable-linger", name], check=False)
    run(["gpasswd", "-a", name, cfg["SSH_GROUP"]], stdout=subprocess.DEVNULL)
    run(["systemctl", "start", f"user@{uid}.service"], check=False)
    # T3 isn't started here: the first link pass (`box _portal t3-pair` from the home box) turns on its
    # socket, and from then on it wakes only when someone uses it
    sb.log_event("user_mirrored", name, home=home_box, uid=uid)


@accounts_locked
def fed_apply_accounts(cfg, st, doc, peers=None):
    reg = sb.registry()
    local = {n: r for n, r in reg["users"].items() if isinstance(r, dict)}
    passwd = {p.pw_name: p.pw_uid for p in pwd.getpwall()}
    passwd.update({f"gid:{g.gr_gid}": g.gr_name for g in grp.getgrall()})
    lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
    uids = {n: u["uid"] for n, u in doc["users"].items() if sbfed.NAME_RE.fullmatch(n) and isinstance(u, dict)
            and isinstance(u.get("uid"), int) and lo <= u["uid"] <= hi}
    for k in half_made(doc["box"], uids, local):
        passwd.pop(k, None)
    for action, name, detail in sbfed.plan_accounts(doc, local, passwd, lo, hi, peers):
        try:
            if action == "rehome":  # its home machine handed the main role to doc's machine
                reg = sb.registry()
                reg["users"][name]["home_box"] = doc["box"]
                save_registry(reg)
                set_comment(name, f"sharedbox copy from {doc['box']}")
                fed_log(st, f"{name} is a copy from {doc['box']} now ({detail} handed it the main role)")
            elif action == "create":
                mirror_create(cfg, name, detail, doc["box"])
                fed_log(st, f"created {name} (uid {detail}) as a copy from {doc['box']}")
            elif action == "resume":
                friend_resume(cfg, name, by=f"fed:{doc['box']}")
                fed_log(st, f"resumed {name} (active on {doc['box']})")
            elif action == "suspend":
                friend_suspend(cfg, name, by=f"fed:{doc['box']}")
                fed_log(st, f"suspended {name}: {detail}")
            elif action == "limits":
                reg = sb.registry()
                reg["users"][name]["limits"] = dict(detail)
                save_registry(reg)
                write_dropins(cfg, name, reg["users"][name], reg["users"][name]["uid"])
                daemon_reload()
                fed_log(st, f"limits for {name} now match {doc['box']}")
            elif action == "conflict" and st["applied"].get("conflict:" + name) != detail:
                st["applied"]["conflict:" + name] = detail
                fed_log(st, f"NOT copying {name}: {detail}")
        except (FriendError, subprocess.CalledProcessError, KeyError, OSError) as ex:
            fed_log(st, f"{action} {name} failed: {ex}")


RECORD_SELF = os.path.join(sb.STATE_DIR, sbrecord.REL, "self.json")
RECORD_PEERS = os.path.join(sb.STATE_DIR, sbrecord.REL, "peers.json")   # root 0600: the others' full records
RECORD_RETRY_S = 1800   # a full record that couldn't be fetched is asked for again after this


def sample_usb_wifi(machine, previous):
    """Remember the latest confirmed sample locally between full-record updates. On removal the
    last positive observation travels with the record, never the time we noticed it was gone."""
    now = int(time.time())
    rows = sbrecord.usb_wifi_history(previous, now=now)
    found = sbrecord.usb_wifi()
    active = {(x["usb"], x["mac"]) for x in rows if x["in_sample"]}
    if active and found is not None:
        path = os.path.join(os.path.dirname(RECORD_SELF), "usb-wifi.json")
        stamp = sbrecord.digest([machine, rows])
        if active == found:
            try:
                sb.write_json(path, {"sample": stamp, "ts": now}, mode=0o600)
            except OSError:
                pass  # the last published sighting still stands
        else:
            try:
                sample = sb.read_json(path, None)
            except (OSError, ValueError, RecursionError):
                sample = None  # an unreadable timestamp cannot invalidate the entire machine record
            if isinstance(sample, dict) and sample.get("sample") == stamp and \
                    type(sample.get("ts")) is int and 0 < sample["ts"] <= now:
                for row in rows:
                    if row["in_sample"]:
                        row["last_seen"] = max(row["last_seen"], sample["ts"])
    return sbrecord.usb_wifi_history(rows, found, now)


def save_record(rec, saved):
    """Sample only the Wi-Fi interfaces on a cache hit, without running daily inventory again."""
    previous = saved.get("usb_wifi") if isinstance(saved, dict) and saved.get("machine") == rec.get("machine") else None
    history = sample_usb_wifi(rec.get("machine"), previous)
    if rec is saved and history == (previous or []):
        return rec
    rec.pop("usb_wifi", None)
    if history:
        rec["usb_wifi"] = history
        while history and len(json.dumps(rec)) > sbrecord.MAX_RECORD_BYTES:
            history.pop()
        if not history:
            del rec["usb_wifi"]
    if rec is not saved:
        sbrecord.remember_drives(rec, saved)
    os.makedirs(os.path.dirname(RECORD_SELF), mode=0o755, exist_ok=True)
    sb.write_json(RECORD_SELF, rec, mode=0o600)
    return rec


def record_self(cfg, me, my_role):
    """This machine's record (lib/sbrecord.py), saved root-only; None if it couldn't be made (never stops a sync).
    Only as root: the serial numbers, drive health and startup files need it (and tests don't run as root)."""
    if os.geteuid() != 0:
        return None
    saved = None
    try:  # once a day, or at once when something it records about the machine itself changed
        saved = sb.read_json(RECORD_SELF, None)
        laptops = []
        for name, (uid, _) in sorted(sb.limited_accounts(cfg).items()):
            try:
                laptops.append(sbrecord.account_laptops(uid, pwd.getpwnam(name).pw_dir, sbrunning._read_owned))
            except Exception as e:  # noqa: BLE001 - one account's odd files never hide the rest
                print(f"record {name}: {e!r}", file=sys.stderr)
        key = sbrecord.change_key(cfg, me, my_role, bool(public_tunnel(cfg)), laptops=laptops)
        if isinstance(saved, dict) and saved.get("key") == key and \
                time.time() - float(saved.get("ts") or 0) < sbrecord.every_s(cfg):
            return save_record(saved, saved)
    except Exception as e:  # noqa: BLE001
        print(f"fed-sync: record key: {e!r}", file=sys.stderr)
        key = ""
    try:
        owners = set(sb.admin_users(cfg))
        owner = sb.owner_account(cfg)
        if owner:
            owners.add(owner.pw_name)
        accts = {}
        for name, (uid, rec) in sorted(sb.limited_accounts(cfg).items()):
            try:
                pw = pwd.getpwnam(name)
                items = sbrunning.running(uid, pw.pw_dir)
            except Exception as e:  # noqa: BLE001 - one account's odd files never hide the rest
                print(f"record {name}: {e!r}", file=sys.stderr)
                continue
            port = int(cfg.get("OWNER_T3_PORT") or 3773) if owner and name == owner.pw_name else \
                (sb.port_range(cfg, uid)[0] if rec else None)
            accts[name] = sbrecord.account_facts(name, uid, pw.pw_dir, dict(rec or {}, t3_port=port), items,
                                                 sbrunning.server_meta, sbrunning._read_owned,
                                                 role="owner" if name in owners else "friend")
        extra = {"treehouse": {"main": my_role == "primary", "public_site": bool(public_tunnel(cfg))},
                 "accounts": accts}
        rec = sbrecord.collect(sb, cfg, me, my_role, sb.STATE_DIR, extra)
        rec["key"] = key
        return save_record(rec, saved)
    except Exception as e:  # noqa: BLE001
        print(f"fed-sync: record: {e!r}", file=sys.stderr)
        return None


def record_here():
    """`record` asked by root on another machine (signed, checked in handle_peer_power): this machine's full
    record, as its roster's record_sha names it."""
    rec = sb.read_json(RECORD_SELF, None)
    if not isinstance(rec, dict):
        return {"ok": False, "error": "no record yet"}
    return {"ok": True, "record": rec, "sha": sbrecord.digest(rec)}


def record_full(cfg, peer, d, peers, now):
    """The full record of `peer` (lib/sbrecord.py): the copy kept in peers.json while its roster's record_sha
    matches; else asked for with a signed request (only while that machine answers, and not again for
    RECORD_RETRY_S after a failure); else the last full copy kept (older, but complete). None when there is none."""
    want = d.get("record_sha")
    have = peers.get(peer) if isinstance(peers.get(peer), dict) else {}
    if want and have.get("sha") == want or not want:
        return sbrecord.clean_record(have.get("record"), peer)
    answering = now - float(d.get("ts") or 0) <= sbfed.OFFLINE_S
    if answering and now - float(have.get("tried") or 0) > RECORD_RETRY_S:
        res = power_ask(cfg, peer, "record", timeout=15, max_bytes=sbrecord.MAX_RECORD_BYTES * 2 + (8 << 10))
        raw = res.get("record") if res.get("ok") else None
        r = sbrecord.clean_record(raw, peer)
        if r:
            # kept under the digest its roster names (even if it changed since: the next roster says so)
            peers[peer] = {"sha": want, "record": r, "got": int(now)}
            return r
        have["tried"] = int(now)
        peers[peer] = have
        print(f"fed-sync: {peer}'s full record: {res.get('error') or 'not a record'}", file=sys.stderr)
    return sbrecord.clean_record(have.get("record"), peer)


def records_publish(cfg, me, mine, docs):
    """Every account's view of every machine's record: this machine's own, plus for each other machine its full
    record (fetched by root, kept in peers.json) or, without one, the friend-level copy in its roster. Both are
    kept after that machine goes down, which is when they're needed."""
    if os.geteuid() != 0:
        return
    try:
        now = time.time()
        recs = {me: (now, mine)} if mine else {}
        peers = sb.read_json(RECORD_PEERS, {}) or {}
        if not isinstance(peers, dict):
            peers = {}
        before = json.dumps(peers, sort_keys=True)
        for peer, d in (docs or {}).items():
            if peer == me or not isinstance(d, dict):
                continue
            try:  # one machine's odd record never stops the others' views
                r = record_full(cfg, peer, d, peers, now) or sbrecord.public_copy(
                    sbrecord.clean_record(d.get("record"), peer))
                if r:
                    sbrecord.view(r, "", False)  # the shape every view needs
                    recs[peer] = (int(d.get("ts") or 0), r)
            except Exception as e:  # noqa: BLE001
                print(f"fed-sync: {peer}'s record: {e!r}", file=sys.stderr)
        peers = {p: v for p, v in peers.items() if p in (docs or {}) and p != me}
        if json.dumps(peers, sort_keys=True) != before:
            os.makedirs(os.path.dirname(RECORD_PEERS), mode=0o755, exist_ok=True)
            sb.write_json(RECORD_PEERS, peers, mode=0o600)
        owners = set(sb.admin_users(cfg))
        owner = sb.owner_account(cfg)
        if owner:
            owners.add(owner.pw_name)
        ids = {}
        for name in sb.limited_accounts(cfg):
            try:
                pw = pwd.getpwnam(name)
                ids[name] = (pw.pw_uid, getattr(pw, "pw_gid", None))
            except KeyError:
                pass
        sbrecord.write_views(sb, sb.STATE_DIR, sbrecord.views(me, recs, sorted(ids), owners, now), owners, ids)
    except Exception as e:  # noqa: BLE001
        print(f"fed-sync: records: {e!r}", file=sys.stderr)
