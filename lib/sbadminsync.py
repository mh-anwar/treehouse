"""`fed-sync`, the pass every 5 minutes: publish this machine's roster, act on the others'."""

import json
import os
import pwd
import sys
import time

import sbcommon as sb
import sbfed
import sbnixremote
import sbpower
import sbrecord
from sbadmincore import FED_KEY, FED_SIGNERS, FED_STATE, fed_me, fed_state, handover_state, run
from sbadminpublic import public_tunnel
from sbadminaccounts import FriendError, friend_record
from sbadminpower import POWER_FILE, power_lock
from sbadminfed import FED_DRIFT, FED_ROSTER, fed_apply_accounts, fed_autotrust, fed_log, record_self, records_publish, user_json
from sbadminsuccessor import follow_witness, witness_offer
from sbadminmain import (
    fed_finish_handover, fed_lock, fed_watch_abandoned, handover_abandoned, handover_recover, roster_handover)


def t3_relink(cfg, name, box, by):
    """`box friends relink NAME [MACHINE]`: link this friend's T3 with their T3 on their other machines (or one) now,
    as they would in their own link pass, skipping its wait after failures. Only the T3 step runs (no sign-ins,
    skills or git identity), so it changes nothing in the account but its T3 link state. The fixing agent uses it
    to check a fix (lib/sblinkfix.py)."""
    _, rec = friend_record(cfg, name, changing=False)
    if rec.get("status", "active") != "active":
        raise FriendError(f"{name} is suspended; their T3 links wait until they're back")
    boxes, me, now = sb.boxes(cfg), fed_me(cfg), time.time()
    if len(boxes) < 2 or me not in boxes:
        raise FriendError("this machine isn't linked with other machines")
    pw = pwd.getpwnam(name)
    st = fed_state()
    docs = {p: d for p, d in st["docs"].items() if p in boxes}
    peers = {p: boxes[p] for p in sbfed.present_on(docs, name, pw.pw_uid, now) if p in boxes}
    if box:
        if box not in peers:
            raise FriendError(f"{name} has no account on {box} that this machine knows of" if box in boxes else
                              f"{sb.printable(box)} isn't one of the machines (see: box friends boxes)")
        peers = {box: peers[box]}
    if not peers:
        raise FriendError(f"{name} has no account on the other machines yet")
    home = rec.get("home_box") or me
    r = user_json(pw, ["link"], {"peers": peers, "self": me, "home": home == me, "force": True, "only_t3": True},
                  timeout=600)
    links = sb.read_json(os.path.join(pw.pw_dir, ".sharedbox", "t3-links.json"), {}) or {}
    res = {p: ("linked" if isinstance(links.get(p), dict) and not links[p].get("fails") else
               "failed: " + sb.printable(str((links.get(p) or {}).get("why") or r.get("error") or "no answer"))[:200])
           for p in peers}
    sb.log_event("t3_relink", by, account=name, result=", ".join(f"{p} {v.split(':')[0]}" for p, v in res.items()))
    return {"ok": True, "links": res, "notes": r.get("notes") or [],
            "message": f"T3 links for {name} on {me}: " + "; ".join(f"{p} {v}" for p, v in res.items()) + "."}


def fed_sync(cfg, a=None):
    force = bool(getattr(a, "force", False))
    boxes = sb.boxes(cfg)
    if len(boxes) < 2 or not os.path.exists(FED_KEY):
        # one machine, or federation not set up (fed-init): only this machine's own record
        me = fed_me(cfg)
        records_publish(cfg, me, record_self(cfg, me, sbfed.role(cfg)), {})
        if os.path.exists(sbnixremote.MARKER):
            sbnixremote.apply_peers(me, {})   # a machine that left BOXES builds nothing here any more
        return
    if handover_recover(cfg):  # a hand-over a crash or reboot left half done: finished or undone first
        cfg = sb.load_config()
    if handover_state().get("pending") or handover_abandoned():  # ask the new main machine before publishing a role
        st0 = fed_state()
        if handover_state().get("pending"):
            fed_finish_handover(cfg, st0, fed_me(cfg), time.time(), sb.friend_users())
        fed_watch_abandoned(cfg, st0, fed_me(cfg), time.time(), sb.friend_users())
        sb.write_json(FED_STATE, st0, mode=0o600)
        cfg = sb.load_config()
    me, my_role, now = fed_me(cfg), sbfed.role(cfg), time.time()
    if me not in boxes:
        print(f"fed-sync: this machine ({me}) isn't in BOXES", file=sys.stderr)
        return
    st = fed_state()
    fed_autotrust(cfg, boxes, me, st)
    friends = sb.friend_users()
    # 1. this box's roster: each account's box-to-box key (made on first use) and, on its home box, the
    #    keys the user added themselves (their laptop)
    users, pws = {}, {}
    for name, rec in friends.items():
        try:
            pws[name] = pwd.getpwnam(name)
        except KeyError:
            continue
        home = rec.get("home_box") or me
        info = user_json(pws[name], ["prepare"], {"home": home == me}, timeout=60) \
            if rec.get("status") == "active" else {}
        keys = ([info["pubkey"]] if info.get("pubkey") else []) + (info.get("own_keys") or [])
        users[name] = {"uid": rec["uid"], "status": rec.get("status", "active"), "home": home,
                       "limits": rec.get("limits") or {}, "keys": keys}
    try:
        with open("/etc/ssh/ssh_host_ed25519_key.pub") as fh:
            host_key = fh.read()
    except OSError:
        host_key = ""
    try:
        power = sbpower.self_report()
    except Exception as e:  # noqa: BLE001 - a missing `ip` must never stop the account sync
        print(f"fed-sync: power report: {e!r}", file=sys.stderr)
        power = None
    with power_lock(POWER_FILE):  # back on after being turned off on purpose: this machine's own hold is over
        cur = sbpower.read_power(POWER_FILE)
        my_holds = cur.get("holds") or {}
        ended = sbpower.end_own_hold(my_holds, me, sbpower.boot_time(), now)
        if ended is not None:
            my_holds = ended
            sbpower.write_power(POWER_FILE, cur.get("machines") or {}, my_holds)
    hs = handover_state()
    my_record = record_self(cfg, me, my_role)
    owner = sb.owner_account(cfg)
    # rosters are readable by every account here and on the other machines: only the friend-level copy goes in,
    # with the full record's digest; root on the others fetches the full one with a signed request (record_full)
    doc = sbfed.build_roster(me, my_role, users, time.time_ns() // 1_000_000, now, host_key,
                             power, my_holds, roster_handover(hs), public=public_tunnel(cfg),
                             record=sbrecord.public_copy(my_record),
                             record_sha=sbrecord.digest(my_record) if my_record else "",
                             recovery=sb.read_json(os.path.join(sb.STATE_DIR, "recovery", "info.json"), None),
                             maintenance=sb.read_json(os.path.join(sb.STATE_DIR, "recovery", "maintenance.json"), None),
                             maintenance_for=sb.read_json(os.path.join(sb.STATE_DIR, "recovery",
                                                                       "maintenance-others.json"), None),
                             nix=nix_offer(), settings=sbfed.shared_settings(cfg) if my_role == "primary" else None,
                             witness=witness_offer(cfg) if my_role == "primary" else None,
                             owner_keys=sbfed.account_key_prints(owner.pw_dir) if owner else None)
    why = "this machine's record is too big for its roster: the others get only its full record" \
        if my_record and "record" not in doc else ""
    if st["applied"].get("record_too_big", "") != why:
        if why:
            fed_log(st, why)
        st["applied"]["record_too_big"] = why
    os.makedirs(os.path.dirname(FED_ROSTER), exist_ok=True)
    with fed_lock(120) as got:  # a hand-over may have changed the role since this run started: then it wrote it
        if not got or sbfed.role(sb.load_config()) != my_role or handover_state() != hs:
            print("fed-sync: the main role moved during this run; the next run publishes", file=sys.stderr)
            return
        sb.write_json(FED_ROSTER, sbfed.wire(doc, FED_KEY), mode=0o644)
    # 2. the other boxes' rosters (signed, newer than the last one seen)
    port = cfg.get("WEB_PORT", "8090")
    for peer, ip in boxes.items():
        if peer == me:
            continue
        w, why = sbfed.fetch(ip, port)
        pdoc = None
        if w is not None:
            pdoc, why = sbfed.unwire(w, FED_SIGNERS, peer)
        if pdoc is not None:
            ok, why = sbfed.check_roster(pdoc, peer, st["serial"].get(peer, 0), now)
            if ok:
                st["serial"][peer] = pdoc["serial"]
                st["docs"][peer] = pdoc
        if why and st["applied"].get("err:" + peer) != why:
            fed_log(st, f"{peer}: {why}")
        st["applied"]["err:" + peer] = why
    # 2a. machine records: every account's view of every machine, from the rosters just fetched
    records_publish(cfg, me, my_record, {p: d for p, d in st["docs"].items() if p in boxes})
    # 2b. what every machine needs to turn the others on and off (lib/sbpower.py): wake addresses, and which
    #     machines were turned off on purpose. Readable by everyone (net-guard, box, the dashboard).
    try:
        fed_power(boxes, me, my_role, now, st, power, my_holds)
    except Exception as e:  # noqa: BLE001
        print(f"fed-sync: power: {e!r}", file=sys.stderr)
    # 2c. a hand-over this machine started that isn't settled yet: asked again with the rosters just fetched (the new
    #     main machine's roster settles it when it can't be asked)
    if hs.get("pending"):
        my_role = fed_finish_handover(cfg, st, me, now, friends)
    # 3. a secondary copies the primary's accounts (fresh rosters only: a box that's been down for days
    #    never suspends anyone). Two machines that both say they are the main one: follow neither, and say so.
    with fed_lock(300) as got:  # a hand-over must not change the role while accounts are copied
        if got and sbfed.role(sb.load_config()) == my_role and \
                fed_follow(cfg, st, my_role, {p: d for p, d in st["docs"].items() if p in boxes and p != me}, now):
            friends = sb.friend_users()
    # 4. keys + ssh config + pinned host keys, then (as the user) T3 links, gh token, git identity
    docs = {p: d for p, d in st["docs"].items() if p in boxes}
    local_uids = {n: r["uid"] for n, r in friends.items() if r.get("status", "active") == "active"}
    keys = sbfed.merge_keys(local_uids, docs, now)
    kh = sbfed.known_hosts_lines(boxes, docs)
    for name, uid in sorted(local_uids.items()):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        payload = {"keys": keys.get(name, []), "ssh": sbfed.ssh_config_lines(boxes, me, name),
                   "known_hosts": kh}
        h = sb.token_hash(json.dumps(payload, sort_keys=True))
        changed = st["applied"].get("keys:" + name) != h
        if changed or force:
            r = user_json(pw, ["apply"], payload, timeout=60)
            if r.get("ok"):
                st["applied"]["keys:" + name] = h
        peers = {p: boxes[p] for p in sbfed.present_on(docs, name, uid, now) if p in boxes}
        try:  # a login just finished on this machine (box fed_nudge): copy it to the other machines now, not in 12 h
            nudged = os.path.getmtime(os.path.join(pw.pw_dir, ".sharedbox", "fed-nudge")) > st["linked"].get(name, 0)
        except OSError:
            nudged = False
        if peers and (changed or force or nudged or now - st["linked"].get(name, 0) > sbfed.LINK_EVERY):
            home = (friends.get(name) or {}).get("home_box") or me
            r = user_json(pw, ["link"], {"peers": peers, "self": me, "home": home == me, "force": force},
                          timeout=600)
            st["linked"][name] = now
            if r.get("notes"):
                fed_log(st, f"{name}: " + "; ".join(r["notes"])[:300])
    # the owner isn't in the registry, and their sign-ins and keys are their own: only the T3 links between the machines
    # are kept working (they end after a month, and new sessions can't move over one that has), and which machines answer
    # is noted (box's fed_peers: without it everything that goes to "the other machines" quietly goes nowhere)
    # ("owner-list": a name of its own, so the first pass that notes it runs at the first sync after an update)
    if owner and owner.pw_name not in local_uids and now - st["linked"].get("owner-list:" + owner.pw_name, 0) > sbfed.LINK_EVERY:
        r = user_json(owner, ["link"], {"peers": {p: ip for p, ip in boxes.items() if p != me}, "self": me, "home": True,
                                        "force": force, "only_t3": True, "note": True}, timeout=600)
        # a machine that didn't answer is tried again in an hour, not in half a day
        st["linked"]["owner-list:" + owner.pw_name] = now - (sbfed.LINK_EVERY - 3600 if r.get("away") or not r.get("ok") else 0)
        if r.get("notes"):
            fed_log(st, f"{owner.pw_name}: " + "; ".join(r["notes"])[:300])
    sb.write_json(FED_STATE, st, mode=0o600)
    # 5. which machines may build Nix derivations for each other (lib/sbnixremote.py)
    if os.path.exists(sbnixremote.MARKER):
        builders = sbnixremote.peers_from(boxes, me, docs, now)
        if sbnixremote.apply_peers(me, builders):
            fed_log(st, "Nix builds: " + (", ".join(sorted(builders)) or "this machine only"))
            sb.write_json(FED_STATE, st, mode=0o600)


def nix_offer():
    """This machine's roster field for Nix builds across machines; makes its root-only key on first use."""
    if not os.path.exists(sbnixremote.MARKER):
        return None
    if not os.path.exists(sbnixremote.KEY):
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "treehouse-nix", "-f", sbnixremote.KEY])
    return sbnixremote.offer()


def fed_follow(cfg, st, my_role, peers, now):
    """Step 3 of fed-sync: a secondary copies the accounts of the one main machine. Two (or a main machine seeing
    another): nobody is followed, logged once and shown by fed-status and `box machines`. True if it applied."""
    mains = sbfed.primaries(peers, now)
    clash = ""
    if my_role == "primary" and mains:
        clash = f"this machine and {' and '.join(mains)} all say they are the main machine"
    elif len(mains) > 1:
        clash = f"{' and '.join(mains)} all say they are the main machine: following none of them"
    if st["applied"].get("mains", "") != clash:
        st["applied"]["mains"] = clash
        if clash:
            fed_log(st, clash)
    if my_role == "secondary" and len(mains) == 1:
        fed_apply_accounts(cfg, st, peers[mains[0]], peers)
        try:
            fed_settings(cfg, st, peers[mains[0]], now)
        except Exception as e:  # noqa: BLE001 - never in the way of the accounts
            print(f"fed-sync: settings: {e!r}", file=sys.stderr)
        try:
            if sbfed.fresh(peers[mains[0]], now):
                for text in follow_witness(cfg, peers[mains[0]].get("witness")):
                    fed_log(st, text)
        except Exception as e:  # noqa: BLE001
            print(f"fed-sync: witness: {e!r}", file=sys.stderr)
        return True
    return False


def fed_settings(cfg, st, doc, now):
    """Compare the main machine's shared settings (its roster's `settings`) with this machine's. SHARE_SETTINGS=on takes them over,
    report (the default) only says what differs, off does nothing. What differs is in FED_DRIFT for fed-status and the
    health check."""
    mode = str(cfg.get("SHARE_SETTINGS") or "report").strip().lower()
    drift = {}
    if mode != "off" and doc.get("settings") and sbfed.fresh(doc, now):
        drift = sbfed.settings_drift(sbfed.shared_settings(cfg), doc["settings"], cfg.get("SETTINGS_OWN"))
        fixed = sb.nix_settings()
        take = {k: v[1] for k, v in drift.items() if k not in fixed and k not in sbfed.NIX_ONLY} if mode == "on" else {}
        if take:
            sb.set_config(take)
            # limits, timers and services follow the file: the same step as after an update
            run(["systemctl", "restart", "--no-block", "treehouse-setup.service"], check=False)
            fed_log(st, f"settings now match {doc['box']}: " + ", ".join(f"{k}={v}" for k, v in sorted(take.items())))
            sb.log_event("fed_settings", None, box=doc["box"], settings=", ".join(sorted(take)))
            drift = {k: v for k, v in drift.items() if k not in take}
    seen = sb.read_json(FED_DRIFT, {}) or {}
    if (seen.get("main"), seen.get("differs") or {}) != (doc.get("box"), drift):
        sb.write_json(FED_DRIFT, {"main": doc.get("box"), "differs": drift, "since": int(now)}, mode=0o644)


def drift_lines():
    d = sb.read_json(FED_DRIFT, {}) or {}
    return [f"{k}: {mine or '(empty)'} here, {theirs or '(empty)'} on {d.get('main')}"
            + (f" (set {sbfed.NIX_ONLY[k]} in /etc/nixos/treehouse.nix, treehouse-switch, restart)" if k in sbfed.NIX_ONLY else "")
            for k, (mine, theirs) in sorted((d.get("differs") or {}).items())]


def fed_power(boxes, me, my_role, now, st, power, my_holds):
    docs = {p: d for p, d in st["docs"].items() if p in boxes and p != me}
    with power_lock(POWER_FILE):
        cur = sbpower.read_power(POWER_FILE)
        machines = sbpower.merge_machines(me, power, my_role, now, docs)
        for n, m in (cur.get("machines") or {}).items():  # a machine whose roster we never got keeps what we had
            if n in boxes and n not in machines:
                machines[n] = m
        holds = sbpower.merge_holds(cur.get("holds") or my_holds, [d.get("holds") for d in docs.values()],
                                    machines, now, own={p: d.get("holds") for p, d in docs.items()})
        sbpower.write_power(POWER_FILE, machines, holds)
    # allowed_signers written before power requests existed trust each key for rosters only
    try:
        text = open(FED_SIGNERS).read()
        up = sbfed.upgrade_signers(text)
        if up != text:
            sbfed.write_private(FED_SIGNERS, up, mode=0o600)
    except OSError:
        pass


def fed_status(cfg, a):
    st = fed_state()
    print(f"this machine: {fed_me(cfg)} ({sbfed.role(cfg)}); signing key: "
          f"{'yes' if os.path.exists(FED_KEY) else 'no (sharedbox-admin fed-init)'}")
    trusted = [ln.split()[0] for ln in open(FED_SIGNERS).read().splitlines() if ln.strip()] \
        if os.path.exists(FED_SIGNERS) else []
    print("trusts: " + (", ".join(trusted) or "nobody yet (sharedbox-admin fed-trust)"))
    for peer, d in sorted(st["docs"].items()):
        age = int((time.time() - d.get("ts", 0)) / 60)
        print(f"  {peer} ({d.get('role')}): {len(d.get('users') or {})} accounts, roster {age} min old"
              + (f"; last problem: {st['applied'].get('err:' + peer)}" if st["applied"].get("err:" + peer) else ""))
    if st["applied"].get("mains"):
        print("main machine: " + st["applied"]["mains"])
    if sbfed.role(cfg) == "secondary" and drift_lines():
        print("settings that differ from the main machine (SHARE_SETTINGS=on takes them over, SETTINGS_OWN keeps some):")
        print("\n".join("  " + x for x in drift_lines()))
    hs = handover_state()
    if hs.get("pending"):
        print(f"hand-over to {hs.get('to')}: not confirmed yet")
    for line in st.get("log", [])[-15:]:
        print("  " + line)
