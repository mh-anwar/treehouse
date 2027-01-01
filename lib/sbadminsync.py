"""`fed-sync`, the pass every 5 minutes: publish this machine's roster, act on the others'."""

import json
import os
import pwd
import sys
import time

import sbcommon as sb
import sbfed
import sbjoin
import sbnixremote
import sbpower
import sbrecord
import sbt3refresh
import sbsuccessorgroup
from sbadmincore import FED_KEY, FED_SIGNERS, FED_STATE, fed_me, fed_state, handover_state, run
from sbadminpublic import public_tunnel
from sbadminaccounts import FriendError, friend_record
from sbadminpower import POWER_FILE, power_lock
from sbadminfed import (
    FED_DRIFT, FED_ROSTER, MACHINES_BOOK, fed_apply_accounts, fed_autotrust, fed_log, record_self, records_publish, signers_edit,
    signers_keys, user_json)
from sbadminsuccessor import follow_witness, witness_offer
from sbadminmain import (
    fed_finish_handover, fed_lock, fed_watch_abandoned, handover_abandoned, handover_recover, roster_handover)
from sbadminjoin import (
    fed_alone, forget_gone, forget_waiting, i_am_main, main_followed, joins_publish, joins_settle, list_follow, list_for_roster, machine_key, nudge, owner_access, owner_offer,
    sync_again, sync_asked_since, sync_pace)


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
    """One pass, and another when a machine said meanwhile that it has news (at most two more: the timer goes on anyway)."""
    for _ in range(3):
        sync_pace()
        start = time.time()
        fed_sync_once(cfg, a)
        if not sync_asked_since(start):
            return
        cfg = sb.load_config()


def fed_accounts(cfg, friends):
    """{name: passwd entry} of every account whose T3 may be linked with other machines."""
    out = {}
    owner = sb.owner_account(cfg)
    for name in [n for n, r in friends.items() if r.get("status", "active") == "active"] + ([owner.pw_name] if owner else []):
        try:
            out[name] = pwd.getpwnam(name)
        except KeyError:
            pass
    return out


def fed_forget(cfg, st, boxes):
    """Machines that were removed, and what the accounts here still have of them. Their open connections go last, once their keys are
    gone (end of the pass)."""
    if len(boxes) >= 2 and not forget_waiting():
        return
    friends = sb.friend_users()
    forget_gone(st, fed_accounts(cfg, friends))
    if len(boxes) < 2 and fed_alone(cfg, st, friends):
        forget_gone(st, fed_accounts(cfg, friends), keys_gone=True)


def fed_pull(cfg, st, boxes, me, now):
    """The other machines' rosters (signed, newer than the last one seen), into st."""
    port = cfg.get("WEB_PORT", "8090")
    for peer, ip in boxes.items():
        if peer == me:
            continue
        try:
            w, why = sbfed.fetch(ip, port)
            pdoc = None
            if w is not None:
                pdoc, why = sbfed.unwire(w, FED_SIGNERS, peer)
            if pdoc is not None:
                ok, why = sbfed.check_roster(pdoc, peer, st["serial"].get(peer, 0), now)
                if ok:
                    if "handover" in pdoc:
                        pdoc["handover"] = sbfed.clean_handover(pdoc["handover"])
                    st["serial"][peer] = pdoc["serial"]
                    st["docs"][peer] = pdoc
        except Exception as e:  # noqa: BLE001 - one machine's answer must not stop what the others say
            why = f"its answer can't be used ({type(e).__name__})"
        if why and st["applied"].get("err:" + peer) != why:
            fed_log(st, f"{peer}: {why}")
        st["applied"]["err:" + peer] = why


def identities_publish(known_hosts, docs):
    """What box's fed_pinned checks before a sign-in goes to another machine: each one's host key, and what the owner account is
    called there. Only from the signed rosters, and only root can change it."""
    names = {}
    for p, d in docs.items():
        own = d.get("owner_ssh") if isinstance(d.get("owner_ssh"), dict) else {}
        name = d.get("owner_name") or own.get("name")
        if isinstance(name, str) and sbfed.OWNER_NAME_RE.fullmatch(name):
            names[p] = name
    d = os.path.join(sb.STATE_DIR, "fed")
    for path, text in ((os.path.join(d, "known_hosts"), "".join(ln + "\n" for ln in known_hosts)),
                       (os.path.join(d, "owner-accounts.json"), json.dumps(names, sort_keys=True))):
        try:
            with open(path) as fh:
                same = fh.read() == text
        except OSError:
            same = False
        if not same:
            sbfed.write_private(path, text, mode=0o644)


def fed_sync_once(cfg, a=None):
    force = bool(getattr(a, "force", False))
    joins_settle(cfg)            # a machine being added or removed when this one stopped: finished first
    cfg = sb.load_config()
    boxes = sb.boxes(cfg)
    if len(boxes) < 2 or not os.path.exists(FED_KEY):
        if os.path.exists(FED_STATE) or forget_waiting():
            st = fed_state()
            if st["docs"] or st["applied"] or forget_waiting():      # the last other machine left
                fed_forget(cfg, st, boxes)
                st["docs"] = {}
                sb.write_json(FED_STATE, st, mode=0o600)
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
    if my_role == "primary":
        i_am_main(me)
    fed_autotrust(cfg, boxes, me, st)
    fed_forget(cfg, st, boxes)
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
    owner_ssh = owner_offer(owner, boxes)

    def about_machines():    # again after the list was taken over: `cfg` and `boxes` are the new ones then
        nonlocal owner_ssh
        owner_ssh = owner_ssh or owner_offer(owner, boxes)
        d = sb.read_json(FED_DRIFT, {}) or {}
        return {**list_for_roster(cfg, boxes, me, my_role), "links": sbjoin.links_of(boxes, me, signers_keys(), st["docs"]),
                "t3_copy": sbt3refresh.report(cfg, me, now) if my_role == "secondary" else None,
                "owner_ssh": owner_ssh, "owner_name": owner.pw_name if owner else None, "differs": sorted(d.get("differs") or {})[:40] if my_role == "secondary" else None}
    successor_keys = sbsuccessorgroup.offer(cfg, me)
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
                             owner_keys=sbfed.account_key_prints(owner.pw_dir) if owner else None, machines={**about_machines(), "successor_keys": successor_keys})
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
    # 2. the other boxes' rosters (signed, newer than the last one seen). The main machine tells the others first when its list of
    #    machines changed, so they take it over now.
    if my_role == "primary":
        said = sbjoin.short(machine_key()) + str(sb.token_hash(json.dumps(doc.get("list"), sort_keys=True)))
        added = any(e["at"] for e in ((doc.get("list") or {}).get("machines") or {}).values())
        if st["applied"].get("list-said") != said and ("list-said" in st["applied"] or added):
            nudge(cfg, [p for p in boxes if p != me])
        st["applied"]["list-said"] = said
    heard = set(st["docs"])
    fed_pull(cfg, st, boxes, me, now)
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
    listed = False
    with fed_lock(300) as got:  # a hand-over must not change the role while accounts are copied
        if got and sbfed.role(sb.load_config()) == my_role:
            others = {p: d for p, d in st["docs"].items() if p in boxes and p != me}
            if fed_follow(cfg, st, my_role, others, now):
                old, friends = friends, sb.friend_users()
                if set(friends) - set(old):
                    sync_again()     # the new accounts' keys are made and published at the start of a pass
            listed = list_follow(cfg, st, my_role, others, now)
    # 3a. BOXES as it is now: the list just taken over, or a machine added or removed here while this ran. New ones are read
    #     at once, ones that left are forgotten.
    cfg = sb.load_config()
    before, boxes = boxes, sb.boxes(cfg)
    if me not in boxes or len(boxes) < 2:
        sb.write_json(FED_STATE, st, mode=0o600)
        sync_again()     # the last other machine left: the next pass clears what the accounts have of it
        return
    if boxes != before:
        fed_pull(cfg, st, {n: ip for n, ip in boxes.items() if before.get(n) != ip}, me, now)
        fed_forget(cfg, st, boxes)
    # a machine heard for the first time can read this one's roster too now: it may have tried in vain a moment ago
    nudge(cfg, [n for n in boxes if n != me and (n not in before and listed or n in st["docs"] and n not in heard)])
    # 3b. what this machine's links look like now goes out in its roster at once, and the main machine hears of a change
    fed_say_links(cfg, st, doc, about_machines(), my_role, hs)
    # 4. keys + ssh config + pinned host keys, then (as the user) T3 links, gh token, git identity
    docs = {p: d for p, d in st["docs"].items() if p in boxes}
    local_uids = {n: r["uid"] for n, r in friends.items() if r.get("status", "active") == "active"}
    keys = sbfed.merge_keys(local_uids, docs, now)
    known = sb.read_json(MACHINES_BOOK, {}) or {}    # a new machine's host key, until its own roster says it
    host_keys = {n: {"host_key": e.get("host_key")} for n, e in (known.get("machines") or {}).items()}
    kh = sbfed.known_hosts_lines(boxes, {**host_keys, **docs})
    identities_publish(kh, docs)
    sbsuccessorgroup.authorize(cfg, docs)
    # A removal can outlive the receipt cache. Confirm every managed update before closing it.
    removing = forget_waiting()
    applied = True
    for name, uid in sorted(local_uids.items()):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        payload = {"keys": keys.get(name, []), "ssh": sbfed.ssh_config_lines(boxes, me, name),
                   "known_hosts": kh}
        h = sb.token_hash(json.dumps(payload, sort_keys=True))
        changed = st["applied"].get("keys:" + name) != h
        if changed or force or removing:
            r = user_json(pw, ["apply"], payload, timeout=60)
            if r.get("ok"):
                st["applied"]["keys:" + name] = h
            else:
                applied = False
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
    if owner and owner.pw_name not in local_uids:
        if not fed_owner(st, owner, boxes, me, docs, now, force, removing):
            applied = False
    if removing and applied and sb.boxes(sb.load_config()) == boxes:
        forget_gone(st, fed_accounts(cfg, friends), keys_gone=True)
    sb.write_json(FED_STATE, st, mode=0o600)
    joins_publish()     # how far new machines are, for the website
    # 5. which machines may build Nix derivations for each other (lib/sbnixremote.py)
    if os.path.exists(sbnixremote.MARKER):
        builders = sbnixremote.peers_from(boxes, me, docs, now)
        if sbnixremote.apply_peers(me, builders):
            fed_log(st, "Nix builds: " + (", ".join(sorted(builders)) or "this machine only"))
            sb.write_json(FED_STATE, st, mode=0o600)


def fed_say_links(cfg, st, doc, about, my_role, hs):
    """Publish the roster again when what it says about the machines changed during this run, and tell the main machine when a
    link came or went (not when only its age did)."""
    def shape(links):
        return {n: [v["key"], bool(v["ts"])] for n, v in (links or {}).items()}
    fresh = {k: v for k, v in about.items() if v is not None}
    changed = shape(fresh.get("links")) != shape(doc.get("links")) or \
        any(fresh.get(k) != doc.get(k) for k in ("list", "list_from", "differs", "backup_on", "owner_ssh"))
    if changed:
        doc = {**{k: v for k, v in doc.items() if k not in about}, **fresh, "serial": max(doc["serial"] + 1, time.time_ns() // 1_000_000),
               "ts": int(time.time())}
        with fed_lock(120) as got:
            if got and sbfed.role(sb.load_config()) == my_role and handover_state() == hs:
                sb.write_json(FED_ROSTER, sbfed.wire(doc, FED_KEY), mode=0o644)
    now_said = json.dumps([shape(fresh.get("links")), fresh.get("differs"), sorted(doc["users"])], sort_keys=True)
    if my_role == "secondary" and st["applied"].get("links-said") != now_said:
        main = (fresh.get("list_from") or {}).get("main")
        if main:
            nudge(cfg, [main])
        st["applied"]["links-said"] = now_said


def fed_owner(st, owner, boxes, me, docs, now, force, removing=False):
    """The owner account's part: with machines that joined with a code, its SSH between them (sbjoin.owner_may); the T3 links."""
    name = owner.pw_name
    payload = owner_access(boxes, me, docs, now)
    h, changed = sb.token_hash(json.dumps(payload, sort_keys=True)), False
    # Leave SSH files alone in groups that never managed them for the owner account.
    managed = any(payload.values()) or "keys:" + name in st["applied"]
    if removing or (managed and (force or st["applied"].get("keys:" + name) != h)):
        if not user_json(owner, ["apply"], payload, timeout=60).get("ok"):
            return False
        changed = True
        if any(payload.values()):
            st["applied"]["keys:" + name] = h
        else:
            st["applied"].pop("keys:" + name, None)
    peers = {p: ip for p, ip in boxes.items() if p != me}
    if changed or force or st["applied"].get("owner-peers") not in (None, peers) \
            or now - st["linked"].get("owner-list:" + name, 0) > sbfed.LINK_EVERY:
        r = user_json(owner, ["link"], {"peers": peers, "self": me, "home": True, "force": force, "only_t3": True, "note": True},
                      timeout=600)
        # a machine that didn't answer is tried again in an hour, not in half a day; a new one at every sync for its first hour
        away = r.get("away") or ([] if r.get("ok") else sorted(peers))
        new = [p for p in away if now - int(((sb.read_json(MACHINES_BOOK, {}) or {}).get("machines") or {}).get(p, {}).get("at") or 0) < 3600]
        st["linked"]["owner-list:" + name] = now - (sbfed.LINK_EVERY if new else sbfed.LINK_EVERY - 3600 if away else 0)
        st["applied"].update({"owner-away": away, "owner-t3": r.get("t3_failed") or {}})
        if r.get("notes"):
            fed_log(st, f"{name}: " + "; ".join(r["notes"])[:300])
    st["applied"]["owner-peers"] = peers
    return True


def nix_offer():
    """This machine's roster field for Nix builds across machines; makes its root-only key on first use."""
    if not os.path.exists(sbnixremote.MARKER):
        return None
    if not os.path.exists(sbnixremote.KEY):
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "treehouse-nix", "-f", sbnixremote.KEY])
    return sbnixremote.offer()


def fed_follow(cfg, st, my_role, peers, now):
    """Step 3 of fed-sync: a secondary copies the accounts of the one main machine it follows (sbjoin.main_of). What is wrong about
    that (another one says it is the main machine too) is logged once and shown by fed-status and `box machines`. True if it
    applied."""
    main, clash = main_followed(peers, now) if my_role == "secondary" else ("", "")
    if my_role == "primary" and sbfed.primaries(peers, now):
        clash = f"this machine and {' and '.join(sbfed.primaries(peers, now))} all say they are the main machine"
    if st["applied"].get("mains", "") != clash:
        st["applied"]["mains"] = clash
        if clash:
            fed_log(st, clash)
    if main:
        fed_apply_accounts(cfg, st, peers[main], peers)
        try:
            fed_settings(cfg, st, peers[main], now)
        except Exception as e:  # noqa: BLE001 - never in the way of the accounts
            print(f"fed-sync: settings: {e!r}", file=sys.stderr)
        try:
            if sbfed.fresh(peers[main], now):
                for text in follow_witness(cfg, peers[main].get("witness")):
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
    signers_edit(fn=sbfed.upgrade_signers)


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
