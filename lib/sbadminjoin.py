"""Adding and removing machines (lib/sbjoin.py has the protocol, docs/joining.md the flow and the threat model).

On the main machine: codes for new machines (JOINS), the list of machines it publishes in its signed roster (BOOK), and
what is still missing between them. On the others: taking that list over. On a new machine: the job that joins.

Files, all root 0600:
  /var/lib/sharedbox/fed/joins.json     the codes' verifiers and how far each new machine is (never a code)
  /var/lib/sharedbox/fed/machines.json  {main, joined, machines, removed, removals}: whom this machine follows, which machines
                                        joined with a code, the keys of removed ones, and what is left of each removal
  /etc/sharedbox/fed/join.json          on a new machine: the code it carries, deleted once it is used or given up
fed/joins-view.json (0640, for the website) and fed/join-result.json (0644) hold what people may see.

Every change is written down before it is made and can be repeated: joins_settle() finishes what a crash or a reboot
left half done, at every fed-sync and every request."""

import grp
import json
import os
import pwd
import socket
import sys
import time

import sbcommon as sb
import sbdistro
import sbfed
import sbjoin
from sbadmincore import FED_KEY, FED_STATE, accounts_locked, fed_me, fed_state, handover_state, run, save_registry
from sbadminaccounts import FriendError, friend_suspend, set_comment
from sbadminpower import power_ask, power_online
from sbadminfed import FED_ROSTER, MACHINES_BOOK, fed_init, fed_log, signers_edit, signers_keys, user_json
from sbadminmain import fed_sync_soon, followed_primaries

JOINS = os.path.join(sb.STATE_DIR, "fed", "joins.json")
JOINS_VIEW = os.path.join(sb.STATE_DIR, "fed", "joins-view.json")
BOOK = MACHINES_BOOK
JOIN_FILE = os.path.join(sbfed.FED_ETC, "join.json")
JOIN_RESULT = os.path.join(sb.STATE_DIR, "fed", "join-result.json")
REGISTERED = os.path.join(sb.STATE_DIR, "successor", "registered.json")     # whom the referee knows (lib/sbadminsuccessor.py)
SYNC_ASKED = os.path.join(sb.STATE_DIR, "fed", "sync-asked")
JOINS_OPEN = 8               # codes waiting at once
JOINS_KEEP_S = 7 * 86400     # how long a finished, cancelled or expired one stays listed
VERIFY_KEEP_S = sbjoin.MAX_HOURS * 3600 + sbjoin.GIVE_UP_S     # the longest a code works, and the longest a machine tries it
REMOVALS_KEEP_S = 30 * 86400
FORGET_TRIES_S = 7 * 86400   # an account whose T3 can't be asked: tried at every sync for this long
TRY_S = (15, 120)            # the new machine asks again after this long, slower each time
SYNC_GAP_S = 3
_join_sleep = _sync_sleep = time.sleep     # tests replace them


def join_lock():
    return sb.file_lock(JOINS + ".lock", wait=50)


def joins_load():
    d = sb.read_json(JOINS, {}) or {}
    return {n: j for n, j in d.items() if isinstance(j, dict)} if isinstance(d, dict) else {}


def joins_save(joins):
    now = time.time()
    keep = {n: j for n, j in joins.items() if j.get("state") in ("open", "recording")
            or now - float(j.get("ended") or j.get("at") or now) < JOINS_KEEP_S}
    os.makedirs(os.path.dirname(JOINS), exist_ok=True)
    sb.write_json_durable(JOINS, keep, mode=0o600)
    joins_publish(keep)


def joins_publish(joins=None):
    """What the website shows: how far each new machine is and what is left of removed ones. No verifier, no key. `open`: a computer
    could still try a code, a used or ended one too, so /api/peer/join answers."""
    cfg, now = sb.load_config(), time.time()
    joins = joins_load() if joins is None else joins
    view = {"joining": [], "removed": [],
            "open": any(j.get("verify") for j in joins.values())}
    for n, j in sorted(joins.items()):
        try:
            view["joining"].append(dict(join_progress(cfg, n, j, now), ended=j.get("ended") or j.get("at")))
        except Exception as e:  # noqa: BLE001 - one odd entry never hides the others
            print(f"joining {n}: {e!r}", file=sys.stderr)
    if sbfed.role(cfg) == "primary":
        view["removed"] = removals_view(cfg)
        from sbt3refresh import evidence
        me, boxes = fed_me(cfg), sb.boxes(cfg)
        for name, doc in fed_state()["docs"].items():
            if name == me or name not in boxes or not isinstance(doc, dict):
                continue
            verified = evidence(cfg, me, doc, now)
            if verified:
                view.setdefault("histories", {})[name] = {
                    "source": me, "ts": doc["ts"], "saved": verified["saved"], "drill": verified.get("drill")}

    try:
        gid = grp.getgrnam(cfg["SERVICE_USER"]).gr_gid
    except KeyError:
        gid = None
    old = sb.read_json(JOINS_VIEW, None)
    if old == json.loads(json.dumps(view)) or old is None and not any(view.get(k) for k in ("joining", "removed", "histories")):
        return
    os.makedirs(os.path.dirname(JOINS_VIEW), exist_ok=True)
    sb.write_json(JOINS_VIEW, view, mode=0o640, owner=(0, gid) if gid is not None and os.geteuid() == 0 else None)


def book_load():
    d = sb.read_json(BOOK, {}) or {}
    d = d if isinstance(d, dict) else {}
    for k in ("machines", "removed", "removals", "forget"):
        if not isinstance(d.get(k), dict):
            d[k] = {}
    return d


def book_save(book):
    now = time.time()
    book["removals"] = {n: r for n, r in book["removals"].items()
                        if r.get("state") == "removing" or now - float(r.get("at") or 0) < REMOVALS_KEEP_S}
    newest = sorted(book["removed"], key=lambda p: -float(book["removed"][p].get("at") or 0))[:sbjoin.MAX_REMOVED]
    book["removed"] = {p: book["removed"][p] for p in newest}
    os.makedirs(os.path.dirname(BOOK), exist_ok=True)
    sb.write_json_durable(BOOK, book, mode=0o600)


def machine_key():
    """This machine's public roster key."""
    try:
        with open(FED_KEY + ".pub") as f:
            return sbfed.key_id(sbfed.clean_key(f.read()) or "")
    except (OSError, IndexError):
        return ""


def machine_host_key():
    try:
        with open("/etc/ssh/ssh_host_ed25519_key.pub") as f:
            return sbfed.clean_key(f.read()) or ""
    except OSError:
        return ""


def boxes_write(boxes):
    """BOXES as this machine keeps it: only itself left means none."""
    line = " ".join(f"{n}={ip}" for n, ip in boxes.items()) if len(boxes) > 1 else ""
    if line != " ".join(f"{n}={ip}" for n, ip in sb.boxes(sb.load_config()).items()):
        sb.set_config({"BOXES": line})


# ---------- the main machine: codes ----------

def not_the_main(cfg, what):
    """Why machines can't be added or removed here now, or ""."""
    if sbfed.role(cfg) != "primary":
        mains = followed_primaries(cfg, time.time())
        return f"Machines are {what} on the main machine" + (f": {mains[0]}." if len(mains) == 1 else ".")
    hs = handover_state()
    if hs.get("pending") or hs.get("stepping"):
        return f"The main machine is moving to {hs.get('to') or 'another machine'} right now. Try again in a few minutes."
    if "BOXES" in sb.nix_settings():
        return ("This machine's list of machines is fixed in its NixOS configuration. Remove BOXES from "
                "services.treehouse.settings in /etc/nixos/treehouse.nix and switch first.")
    return ""


def machine_add(cfg, by, req):
    """`box machines add NAME`: a code for one new machine of that name. The answer is the only place it is ever shown."""
    name = str(req.get("box") or "").strip().lower()
    if not sbjoin.NAME_RE.fullmatch(name) or not name[0].isalpha() or name.endswith("-"):
        return {"ok": False, "error": "A machine's name has small letters, digits and dashes, and starts with a letter."}
    why = not_the_main(cfg, "added")
    if why:
        return {"ok": False, "error": why}
    try:
        hours = float(req.get("hours") or sbjoin.HOURS)
    except (TypeError, ValueError):
        hours = 0
    if not 0 < hours <= sbjoin.MAX_HOURS:
        return {"ok": False, "error": f"A code works for at most {sbjoin.MAX_HOURS} hours."}
    boxes, me, ip = sb.boxes(cfg), fed_me(cfg), sb.tailscale_ip4()
    if not ip or not sb.BOX_IP_RE.fullmatch(ip) or not sbjoin.NAME_RE.fullmatch(me):
        return {"ok": False, "error": "This machine isn't signed in to Tailscale, so a new one couldn't reach it."}
    if name == me:
        return {"ok": False, "error": f"{name} is this machine."}
    if name in boxes and not req.get("replace"):
        return {"ok": False, "linked": True, "error": f"{name} is linked already. If it was set up again (reinstalled, a new "
                                                      f"drive), add it with --replace: the old one is then removed when the new one joins."}
    if len(set(boxes) | {me, name}) > sbjoin.MAX_MACHINES:
        return {"ok": False, "error": f"At most {sbjoin.MAX_MACHINES} machines can be linked."}
    if not os.path.exists(FED_KEY):
        fed_init(cfg)
    code, now = sbjoin.new_code(ip), int(time.time())
    with join_lock():
        joins = joins_load()
        cur = joins.get(name) or {}
        boxes = sb.boxes(sb.load_config())
        previous = {"ip": boxes.get(name, ""), "key": signers_keys().get(name, "")}
        replacing = any(previous.values())
        if replacing and not req.get("replace"):
            return {"ok": False, "linked": True, "error": f"{name} is already known. Check its identity before using --replace."}
        if cur.get("state") == "recording":
            return {"ok": False, "error": f"{name} is joining right now."}
        if sum(j.get("state") == "open" and float(j.get("expires") or 0) > now for n, j in joins.items() if n != name) >= JOINS_OPEN:
            return {"ok": False, "error": "Too many codes are waiting already. Cancel one first."}
        joins[name] = {"state": "open", "by": by, "created": now, "expires": now + int(hours * 3600), "main": me,
                       "verify": sbjoin.verifier(code, name), "replace": replacing, "previous": previous,
                       "owner_out": bool(req.get("owner_ssh"))}
        joins_save(joins)
    sb.log_event("machine_code", by, machine=name, hours=hours)
    return {"ok": True, "name": name, "main": me, "main_ip": ip, "code": code, "expires": now + int(hours * 3600),
            "message": f"The code for {name} works once, for {hours:g} hours. The installer asks for it."}


def machine_cancel(cfg, by, name):
    """`box machines cancel NAME`: a code nobody used stops working. One that was used: the machine is removed."""
    name = str(name or "").strip().lower()
    with join_lock():
        joins = joins_load()
        j = joins.get(name)
        if j and j.get("state") == "open":
            joins[name] = dict(j, state="cancelled", ended=int(time.time()))
            joins_save(joins)
            sb.log_event("machine_code_cancelled", by, machine=name)
            return {"ok": True, "message": f"The code for {name} doesn't work any more."}
    if j and j.get("state") in ("recording", "recorded"):
        return {"ok": False, "used": True, "error": f"{name} has used its code already. To undo it: box machines remove {name}"}
    return {"ok": False, "error": f"No code for {name or 'that machine'} is waiting."}


# ---------- the main machine: a new machine asks ----------

JOIN_REFUSED = {"ok": False, "error": "not accepted"}     # the same for an unknown name and a wrong code


def handle_peer_join(cfg, rid, req):
    """POST /api/peer/join, passed on by the website, which checks nothing: the proof decides. Whoever can't prove the code
    learns nothing, not even whether that name is expected."""
    body, ip = req.get("wire"), str(req.get("ip") or "").removeprefix("::ffff:")
    if not isinstance(body, dict):
        return JOIN_REFUSED
    name, say = sbjoin.peek_name(body), []
    with join_lock():
        joins_settle_locked(cfg)
        cfg = sb.load_config()
        joins = joins_load()
        j = joins.get(name)
        if not j or not isinstance(j.get("verify"), dict):
            return JOIN_REFUSED
        doc = sbjoin.check_request(body, j["verify"])
        if doc is None:
            j["wrong"] = {"n": int((j.get("wrong") or {}).get("n") or 0) + 1, "ip": ip[:45], "at": int(time.time())}
            joins_save(joins)
            return JOIN_REFUSED
        res = join_decide(cfg, joins, name, doc, body, ip, say)
    for args in say:          # outside the lock: a slow mail server must not hold up the next one
        tell_owner(cfg, *args)
    return {"ok": True, "answer": sbjoin.make_answer(j["verify"], body, res, FED_KEY if res.get("key") else "")}


def join_target_matches(j, name, boxes, pins):
    """The code authorizes one specific change. A crash may have applied its new pin before its address."""
    old = j.get("previous") or {}
    if j.get("replace") and not old:
        return False  # old replacement codes did not bind the previous identity
    allowed = {(old.get("ip", ""), old.get("key", ""))}
    if j.get("state") == "recording":
        allowed.update(((old.get("ip", ""), j["key"]), (j["ip"], j["key"])))
    return (boxes.get(name, ""), pins.get(name, "")) in allowed


def join_decide(cfg, joins, name, doc, body, ip, say):
    """The answer to a request that proved the code. `final`: asking again won't help."""
    j, now = joins[name], int(time.time())
    boxes, me, my_ip = sb.boxes(cfg), fed_me(cfg), sb.tailscale_ip4()

    def no(error, final=True):
        return {"ok": False, "error": error, "final": final, "name": name, "main": me}
    if doc["name"] != name or doc.get("main") != my_ip:
        return no("this code is for another machine")
    if ip != doc.get("ip") or not sb.BOX_IP_RE.fullmatch(ip) or ip == my_ip:
        return no("the request didn't come from the new machine's own Tailscale address", final=False)
    key = sbfed.clean_key(doc.get("key") or "") or ""
    key = sbfed.key_id(key) if key.startswith("ssh-ed25519 ") else ""
    same = bool(key) and j.get("key") == key and j.get("state") in ("recording", "recorded")
    if j["state"] in ("recording", "recorded") and not same:
        j["other"] = {"ip": ip, "at": now}
        sb.log_event("machine_code_twice", None, machine=name, first=j.get("ip"), second=ip)
        join_alarm(name, j, ip, say)
        joins_save(joins)
        return no("another computer used this code already")
    if same and j["state"] == "recorded" and j.get("ip") != ip:
        return no("this machine joined from another address before; add it again with --replace")
    if j["state"] == "cancelled":
        return no("this code was cancelled")
    if j["state"] == "open" and now > float(j.get("expires") or 0):
        j.update(state="expired", ended=now)
        joins_save(joins)
    if j["state"] == "expired":
        return no("this code has expired")
    if next((n for n, i in boxes.items() if i == ip and n != name), ""):
        return no("that address belongs to a machine that is linked already")
    why = not_the_main(cfg, "added")
    if why:      # a move of the main role ends within minutes; a machine that isn't the main one any more stays so
        return no(why, final=sbfed.role(cfg) != "primary" or "BOXES" in sb.nix_settings())
    if j["state"] == "open" and not join_target_matches(j, name, boxes, signers_keys()):
        return no("the existing machine changed since this code was made. Check it and make a new code")
    if doc["op"] == "check":
        seen = [s for s in j.get("seen") or [] if s.get("ip") != ip][-4:] + [{"ip": ip, "at": now}]
        cap = max(float(j["expires"]), float(j["created"]) + sbjoin.CHECK_MAX_S)
        j.update(seen=seen, expires=int(min(cap, max(float(j["expires"]), now + sbjoin.CHECK_KEEPS_S))))
        joins_save(joins)
        return {"ok": True, "name": name, "main": me, "expires": j["expires"]}
    if not key or not sbjoin.signed_by(body, key):
        return no("the request isn't signed with the new machine's own key")
    pins = signers_keys()
    if key == machine_key() or any(sbfed.key_id(k) == key for n, k in pins.items() if n != name):
        return no("that key belongs to another machine")
    if j["state"] != "recorded":      # after that, the same machine only gets the same answer again
        host = sbfed.clean_key(doc.get("host_key") or "")
        j.update(state="recording", key=key, ip=ip, at=j.get("at") or now, host_key=sbfed.key_id(host) if host else "",
                 version=str(doc.get("version") or "")[:40])
        joins_save(joins)          # first written down, then done: a crash in between is finished by joins_settle
        if not join_record(cfg, joins, name):
            return no("the existing machine changed during enrollment. Check it and make a new code")
        cfg = sb.load_config()
        fed_sync_soon()
        say.append((f"{name} joined your machines", f"{name} ({ip}) proved its code and is linked with the others now. If that "
                    f"wasn't you: box machines remove {name}"))
    lst = sbjoin.make_list(sb.boxes(cfg), me, signers_keys(), machine_key(), book_load())
    return {"ok": True, "name": name, "main": me, "main_ip": my_ip, "key": machine_key(), "list": lst}


def tell_owner(cfg, subject, text, urgent=False):
    """Email when it is set up, else the owner account's inbox. urgent: now, also when messages are kept for the daily digest."""
    if not sb.notify_now(cfg, subject, text, "decision" if urgent else "routine"):
        return
    try:
        import sbmail
        if sbmail.configured(cfg):
            return sbmail.send(cfg, subject, text)
    except Exception as e:  # noqa: BLE001 - then the inbox
        print(f"mail: {e!r}", file=sys.stderr)
    try:
        import sbmsg
        owner = sb.owner_account(cfg)
        if owner:
            sbmsg.deliver_system(owner.pw_name, subject, {"context": text, "via": "sharedbox-admin"}, "high" if urgent else "normal")
    except Exception as e:  # noqa: BLE001 - `box machines` and the dashboard say it too
        print(f"inbox: {e!r}", file=sys.stderr)


def join_alarm(name, j, ip, say):
    """Two computers proved the same code: one of them is a stranger. Said once, at once."""
    if j.get("alarmed"):
        return
    j["alarmed"] = True
    say.append((f"Two computers used the code for {name}", f"{j.get('ip')} joined as {name}, then {ip} tried the same code and was "
               f"refused. If a stick or a code got into someone else's hands, the one that joined may be theirs. Compare {j.get('ip')} "
               f"with the Tailscale address of your own computer; if it isn't the same, remove {name} on the Machines tab "
               f"(box machines remove {name}).", True))


def join_record(cfg, joins, name):
    """Make the new machine one of the linked ones, from what `joins[name]` says. Can be repeated. The key is trusted
    before the name is listed, so nothing ever sees the name without its key."""
    j = joins[name]
    boxes, me = sb.boxes(cfg), fed_me(cfg)

    def unchanged(text):
        # signers_edit invokes this with the signers lock held, including after crash recovery.
        if not join_target_matches(j, name, sb.boxes(sb.load_config()), signers_keys()):
            raise ValueError("enrollment target changed")
        return text

    try:
        signers_edit(add={name: j["key"]}, fn=unchanged)
    except ValueError:
        j.update(state="cancelled", ended=int(time.time()))
        joins_save(joins)
        return False
    previous = j.get("previous") or {}
    old = previous.get("key")
    book = book_load()
    if old and sbfed.key_id(old) != j["key"]:      # --replace: the old machine of this name is out for good
        book["removed"][sbjoin.short(old)] = {"name": name, "at": int(time.time())}
        forget_note(book["forget"], name, previous["ip"], old)
        forget_state(name)
        copies_adopt(cfg, name)
    book["removed"].pop(sbjoin.short(j["key"]), None)
    book["removals"].pop(name, None)
    book["machines"][name] = {"ip": j["ip"], "key": j["key"], "host_key": j.get("host_key") or "", "at": j["at"],
                              "owner_out": bool(j.get("owner_out"))}
    book_save(book)
    boxes = dict(boxes) if me in boxes else {me: sb.tailscale_ip4(), **boxes}
    boxes[name] = j["ip"]
    boxes_write(boxes)
    j.update(state="recorded")
    joins_save(joins)
    sb.log_event("machine_joined", j.get("by"), machine=name, address=j["ip"], key=sbjoin.short(j["key"]))
    return True


def forget_state(name):
    """What fed-sync remembers about a machine whose key changed: its old serial must not refuse the new one's rosters."""
    st = fed_state()
    for k in ("docs", "serial"):
        st[k].pop(name, None)
    sb.write_json(FED_STATE, st, mode=0o600)


def joins_settle(cfg):
    try:
        with join_lock():
            joins_settle_locked(cfg)
    except TimeoutError:
        pass


def joins_settle_locked(cfg):
    """Finish what a crash left half done, and close codes whose time ran out."""
    joins, now, changed = joins_load(), time.time(), False
    for name, j in list(joins.items()):
        if j.get("state") == "recording" and sbfed.role(cfg) == "primary":
            join_record(cfg, joins, name)
            cfg, joins = sb.load_config(), joins_load()
        elif j.get("state") == "open" and now > float(j.get("expires") or 0):
            j.update(state="expired", ended=int(now))
            changed = True
        elif j.get("verify") and j.get("state") not in ("open", "recording") and now - float(j.get("created") or 0) > VERIFY_KEEP_S:
            j.pop("verify")        # nothing can still try this code: until then a second computer is refused and reported
            changed = True
    if changed:
        joins_save(joins)
    for name, r in list(book_load()["removals"].items()):
        if r.get("state") == "removing":
            remove_record(cfg, name)


# ---------- the main machine: removing ----------

def machine_remove(cfg, by, name):
    """`box machines remove NAME`: out of the list here and, through the signed list, on every other machine; its key is never
    believed again. NAME itself is told when it is on, so it stops counting itself in."""
    name = str(name or "").strip().lower()
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    why = not_the_main(cfg, "removed")
    if why:
        return {"ok": False, "error": why}
    if name == me:
        return {"ok": False, "error": f"{name} is the main machine. Move that role first: box machines main OTHER"}
    pins = signers_keys()
    if name not in boxes and name not in pins:
        return {"ok": False, "error": f"{name or 'That'} isn't one of the linked machines ({', '.join(boxes) or 'none'})."}
    told = {}
    if name in boxes and name in power_online(cfg, me):
        told = power_ask(cfg, name, "unlinked", by=by, timeout=20)
    with join_lock():
        book = book_load()
        book["removals"][name] = {"state": "removing", "by": by, "at": int(time.time()), "key": pins.get(name) or "",
                                  "ip": boxes.get(name) or "", "told": bool(told.get("ok")),
                                  "left": removal_left(cfg, name, boxes, told)}
        book_save(book)
        remove_record(cfg, name)
        joins = joins_load()
        if name in joins:
            joins[name].update(state="removed", ended=int(time.time()))
            joins[name].pop("verify", None)
            joins_save(joins)
        left = book_load()["removals"][name]["left"]
    sb.log_event("machine_removed", by, machine=name)
    fed_sync_soon()
    rest = [n for n in boxes if n not in (me, name)]
    msg = f"{name} is removed" + (" and knows it" if told.get("ok") else "") + "."
    if rest:
        msg += f" {', '.join(rest)} {'forgets' if len(rest) == 1 else 'forget'} it within a few minutes, or once back on."
    return {"ok": True, "message": msg, "left": left, "told": bool(told.get("ok"))}


def remove_record(cfg, name):
    """The change itself, from book["removals"][name]. Can be repeated. The name goes before the key: a listed name
    without a key would be trusted on first contact."""
    book = book_load()
    r = book["removals"].get(name) or {}
    boxes = sb.boxes(sb.load_config())
    boxes.pop(name, None)
    boxes_write(boxes)
    forget_state(name)
    book["machines"].pop(name, None)
    forget_note(book["forget"], name, r.get("ip") or "", r.get("key") or "")
    if r.get("key"):
        book["removed"][sbjoin.short(r["key"])] = {"name": name, "at": int(r.get("at") or time.time())}
    signers_edit(drop=[name])
    copies_adopt(cfg, name)
    r["state"] = "removed"
    book_save(book)


def removal_left(cfg, name, boxes, told):
    """What removing a machine can't take back, as finished sentences."""
    out = []
    if not told.get("ok"):
        out.append(f"{name} couldn't be told ({sb.printable(str(told.get('error') or 'it is off'))[:200]}). It has no access any more, but it still "
                   "counts itself in until it is set up again.")
    if name not in signers_keys():
        out.append(f"This machine never had {name}'s key, so it can't tell the others which one to forget: take {name} out of the list "
                   "on each of them (box friends boxes).")
    out.append(f"{name} is still in the Tailscale network: remove it there too, if it is gone for good.")
    out.append(f"Sign-ins that were copied to {name} (GitHub, Claude) still work there. If it was lost or stolen, sign out "
               "of them everywhere and sign in again.")
    out.append(f"Whoever controlled {name} could sign in as any friend on the other machines while it was linked. If it was in the wrong hands, "
               "check those accounts there for keys, servers and scheduled jobs nobody knows.")
    if name in (sb.read_json(REGISTERED, None) or {}):
        out.append(f"The referee of the Successor rule still counts {name} in: box successor setup.")
    keeps = backups_kept_on(cfg, name)
    if keeps:
        out.append(f"{name} kept the backups of {', '.join(keeps)}: choose another place for them (box backup).")
    doc = fed_state()["docs"].get(name) or {}
    out += owner_key_left(cfg, name, doc)
    return out


def backup_on(cfg, boxes):
    """The linked machine that keeps this one's backups, or ""."""
    repo = str(cfg.get("BACKUP_DIR") or "")
    return next((n for n, ip in boxes.items() if repo.startswith(f"rest:http://{ip}:")), "")


def backups_kept_on(cfg, name):
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    out = [n for n, d in fed_state()["docs"].items() if n in boxes and n != name and isinstance(d, dict) and d.get("backup_on") == name]
    return sorted(out + ([me] if backup_on(cfg, boxes) == name else []))


def owner_key_left(cfg, name, doc):
    """Keys the owner account wrote by hand that the removed machine says are its own. Only reported: a machine can name any key,
    so removing what it names could lock the owner account out."""
    owner = sb.owner_account(cfg)
    prints = {p for p in doc.get("owner_keys") or [] if isinstance(p, str)} if isinstance(doc.get("owner_keys"), list) else set()
    if not owner or not prints:
        return []
    out = []
    for path in (os.path.join(owner.pw_dir, ".ssh", "authorized_keys"), f"/etc/ssh/authorized_keys.d/{owner.pw_name}"):
        try:
            with open(path, errors="replace") as f:
                hits = [ln for ln in sbfed.outside_block(f.read()).splitlines() if sbfed.key_print(ln) in prints]
        except OSError:
            continue
        if hits:
            out.append(f"A key that {name} calls its own is still allowed to sign in as {owner.pw_name} here, in {path}: "
                       "take it out if no other computer uses it.")
    return out


def unlinked_here(cfg, frm, by):
    """The main machine removed this one: stand alone from now on. Accounts, files and servers stay. Only from the machine this one
    follows: a main machine follows nobody, and what `frm` says about its own role doesn't count."""
    with join_lock():
        book = book_load()
        if sbfed.role(cfg) != "secondary" or not book.get("main") or book["main"] != frm:
            return {"ok": False, "error": f"{frm} isn't the main machine this one follows"}
        fixed = sorted({"BOXES", "BOX_ROLE"} & set(sb.nix_settings()))
        if fixed:
            return {"ok": False, "error": f"{', '.join(fixed)} is fixed in its NixOS configuration"}
        gone, pins = {}, signers_keys()
        for n, ip in sb.boxes(cfg).items():
            if n != fed_me(cfg):
                forget_note(gone, n, ip, pins.get(n) or "")
        book_save({"machines": {}, "removed": {}, "removals": {}, "forget": {**book["forget"], **gone}})
        updates = {"BOXES": "", "BOX_ROLE": "primary"}
        if str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower() == "watch":
            updates["SUCCESSOR_MODE"] = "off"
        sb.set_config(updates)
        signers_edit(keep=[])
    sb.write_json(JOIN_RESULT, {"state": "removed", "main": frm, "at": int(time.time())}, mode=0o644)
    sb.log_event("machine_unlinked", by, main=frm)
    fed_sync_soon()
    return {"ok": True}


# ---------- every machine: whom it follows ----------

def main_followed(peers, now):
    """(the main machine this secondary follows, what is wrong about it): sbjoin.main_of with what this machine knows."""
    return sbjoin.main_of(book_load().get("main") or "", fed_me(sb.load_config()), peers, handover_state(), now)


def i_am_main(me):
    """The main machine follows nobody: whom it followed before must not count any more."""
    with join_lock():
        book = book_load()
        if book.get("main") and book["main"] != me:
            book["main"] = me
            for k in ("why", "joined"):
                book.pop(k, None)
            book_save(book)


# ---------- every machine: the list, and what changes with it ----------

def list_for_roster(cfg, boxes, me, my_role):
    """This machine's roster fields about the machines."""
    book = book_load()
    out = {"backup_on": backup_on(cfg, boxes)}
    if my_role == "primary":
        out["list"] = sbjoin.make_list(boxes, me, signers_keys(), machine_key(), book)
    else:
        out["list_from"] = {"main": book.get("main") or "", **({"why": str(book["why"])[:200]} if book.get("why") else {})}
    return out


def list_follow(cfg, st, my_role, peers, now):
    """A secondary takes new and removed machines from the signed list of the main machine it follows. True when BOXES changed."""
    if my_role != "secondary":
        return False
    frm, _ = main_followed(peers, now)
    if not frm or not sbfed.fresh(peers[frm], now):
        return False
    with join_lock():
        book = book_load()
        before = json.dumps(book, sort_keys=True)
        book["main"] = frm
        lst = sbjoin.clean_list(peers[frm].get("list"))
        changed = list_apply(cfg, st, book, lst, fed_me(cfg), frm) if lst else False
        if json.dumps(book, sort_keys=True) != before:
            book_save(book)
    copies_settle(cfg, st, peers[frm], book)
    return changed


@accounts_locked
def copies_settle(cfg, st, doc, book):
    """Accounts copied from a machine that was removed or replaced. One the main machine lists with that number is its copy now, whatever
    home it names. Any other is suspended (a member can only have brought it in by calling itself the main machine), once:
    whoever turns it on again afterwards decided that."""
    gone, boxes = {r["name"] for r in book["removed"].values()} - {doc["box"]}, sb.boxes(sb.load_config())
    reg, users = sb.registry(), doc.get("users") or {}
    for name, rec in sorted(reg["users"].items()):
        home = rec.get("home_box") if isinstance(rec, dict) else None
        if not home or home not in gone:
            continue
        # a new machine has that name: only what came before it did
        if home in boxes and int(rec.get("created") or 0) >= int((book["machines"].get(home) or {}).get("at") or 0):
            continue
        u = users.get(name) or {}
        if u.get("uid") == rec.get("uid") and (u.get("status") == "active" or u.get("home") in (None, doc["box"])):
            rec["home_box"] = doc["box"]
            save_registry(reg)
            set_comment(name, f"sharedbox copy from {doc['box']}")
            fed_log(st, f"{name} is a copy from {doc['box']} now (the machine it came from was removed)")
        elif rec.get("status", "active") == "active" and st["applied"].get("left-behind:" + name) != home:
            try:
                friend_suspend(cfg, name, by=f"fed:{doc['box']}")
                st["applied"]["left-behind:" + name] = home
                fed_log(st, f"suspended {name}: it came from a machine that was removed")
            except (FriendError, OSError) as e:
                fed_log(st, f"suspending {name} failed: {e}")
            reg = sb.registry()


@accounts_locked
def copies_adopt(cfg, name):
    """The main machine, when `name` leaves: accounts it still counted as copies from there are its own from now on. Without
    it the others would take them for accounts nobody keeps any more."""
    reg = sb.registry()
    mine = [n for n, r in reg["users"].items() if isinstance(r, dict) and r.get("home_box") == name]
    for n in mine:
        reg["users"][n].pop("home_box")
    if mine:
        save_registry(reg)
    for n in mine:
        set_comment(n, "sharedbox")


def list_apply(cfg, st, book, lst, me, frm):
    boxes, pins = sb.boxes(cfg), signers_keys()
    todo = sbjoin.plan(lst, boxes, pins, me, frm, everything=bool(book.get("joined")))
    new, add, drop, moved = dict(boxes), {}, [], []
    clash = []
    for what, name, d in todo:
        if what == "remove":
            new.pop(name, None)
            drop.append(name)
        elif what in ("add", "move"):
            new[name] = d["ip"]
            add[name] = d["key"]
        else:
            clash.append(f"{name}: {d}")
        if what != "conflict":
            moved.append(f"{'removed' if what == 'remove' else 'added' if what == 'add' else 'new address of'} {name}")
    book["machines"] = {n: e for n, e in lst["machines"].items() if e["at"]}
    book["removed"] = lst["removed"]
    book["why"] = "; ".join(clash)
    if st["applied"].get("list:clash", "") != book["why"]:
        st["applied"]["list:clash"] = book["why"]
        if clash:
            fed_log(st, "machine list: " + book["why"])
    if not moved:
        return False
    if "BOXES" in sb.nix_settings():
        book["why"] = "its list of machines is fixed in its NixOS configuration"
        return False
    replaced = [n for n in drop if n in new]       # gone and back under the same name: a machine that was set up anew
    for n in drop:
        forget_note(book["forget"], n, boxes.get(n) or "", pins.get(n) or "")
    book_save(book)
    signers_edit(add={n: k for n, k in add.items() if n not in replaced})
    if drop:       # names go before keys, keys come before names
        boxes_write({n: ip for n, ip in new.items() if n not in replaced})
        signers_edit(drop=drop)
        for n in drop:
            for k in ("docs", "serial"):
                st[k].pop(n, None)
        signers_edit(add={n: k for n, k in add.items() if n in replaced})
    if me not in new:
        new = {me: sb.tailscale_ip4(), **new}
    boxes_write(new)
    fed_log(st, f"machine list from {frm}: " + ", ".join(moved))
    sb.log_event("machine_list", None, main=frm, changes=", ".join(moved)[:300])
    return True


def machine_follow(cfg, by, name):
    """`box machines follow NAME`, on a machine that isn't the main one: the owner says NAME really is the main machine now
    (the old one is gone and can't say so itself)."""
    name = str(name or "").strip().lower()
    if sbfed.role(cfg) == "primary":
        return {"ok": False, "error": "This is the main machine itself."}
    if name not in sb.boxes(cfg) or name == fed_me(cfg):
        return {"ok": False, "error": f"{name or 'That'} isn't one of the other machines."}
    doc = fed_state()["docs"].get(name)
    if not sbfed.fresh(doc, time.time()) or doc.get("role") != "primary":
        return {"ok": False, "error": f"{name} doesn't say it is the main machine."}
    with join_lock():
        book = book_load()
        book["main"] = name
        book_save(book)
    sb.log_event("machine_follow", by, main=name)
    fed_sync_soon()
    return {"ok": True, "message": f"This machine takes its list of machines from {name} now."}


def machine_owner_ssh(cfg, by, name, on):
    """`box machines owner-ssh NAME on|off`: may the owner account sign in from NAME on the other machines?"""
    why = not_the_main(cfg, "changed")
    if why:
        return {"ok": False, "error": why}
    name = str(name or "").strip().lower()
    with join_lock():
        book = book_load()
        if name not in book["machines"]:
            return {"ok": False, "error": f"{name or 'That machine'} wasn't added with a code, so its sign-ins are as they were set up."}
        book["machines"][name]["owner_out"] = bool(on)
        book_save(book)
    sb.log_event("machine_owner_ssh", by, machine=name, on=bool(on))
    fed_sync_soon()
    return {"ok": True, "message": f"Your own account {'can' if on else 'can no longer'} sign in from {name} on the other machines. "
                                   "They follow within a few minutes."}


def owner_access(boxes, me, docs, now):
    """The owner account's managed keys and SSH names on this machine (sbjoin.owner_may), as `box _fed-user apply` takes them."""
    machines = book_load()["machines"]
    keys, names, to = [], {}, {}
    for p, ip in boxes.items():
        d = docs.get(p) or {}
        own = d.get("owner_ssh") if isinstance(d.get("owner_ssh"), dict) else {}
        key, user = sbfed.clean_key(own.get("key") or ""), str(own.get("name") or "")
        if p == me or not key or not sbfed.NAME_RE.fullmatch(user) or now - int(d.get("ts") or 0) > sbfed.KEEP_KEYS_DAYS * 86400:
            continue
        if sbjoin.owner_may(p, me, machines):
            keys.append(sbfed.key_id(key) + f" {user}@{p}")
        if sbjoin.owner_may(me, p, machines):
            names[p], to[p] = user, ip
    ssh = []
    for p, user in names.items():
        ssh += ([""] if ssh else []) + sbfed.ssh_config_lines({p: to[p]}, me, user)
    return {"keys": keys, "ssh": ssh, "known_hosts": sbfed.known_hosts_lines(to, docs)}


def owner_offer(owner, boxes):
    """This machine's owner_ssh roster field: the owner account's name and its key for the other machines, made on first use.
    None in a group where no machine joined with a code: there, everything stays as it was set up."""
    if not owner or len(boxes) < 2 or not book_load()["machines"]:
        return None
    key = sbfed.clean_key(user_json(owner, ["prepare"], {"home": False}, timeout=60).get("pubkey") or "")
    return {"name": owner.pw_name, "key": sbfed.key_id(key)} if key else None


# ---------- every machine: forgetting one that left ----------

def forget_note(todo, name, ip, key):
    """Write down that this machine left (book["forget"]), by its key: the same name may belong to a new machine a moment later."""
    todo.setdefault(sbjoin.short(key) or f"ip:{ip}", {"name": name, "ip": ip, "at": int(time.time()), "done": []})


def forget_waiting():
    return bool(book_load()["forget"])


def forget_gone(st, accounts, keys_gone=False):
    """Machines that were removed or replaced, by command or by the main machine's list: every account forgets its T3 link with them
    and ends the sessions they opened here, and their backups are no longer taken. accounts: {name: passwd entry}. A list changed by
    hand (box friends boxes) ends none of that: it may be a moment's edit. keys_gone: its keys are out of every account now, so what
    is still open from its address (SSH keeps a connection for reuse) is cut and can't come back."""
    for k, f in list(book_load()["forget"].items()):
        name, done = f["name"], list(f.get("done") or [])
        for a, pw in accounts.items():
            if a not in done and user_json(pw, ["forget"], {"name": name, "ip": f["ip"]}, timeout=180).get("ok"):
                done.append(a)
                st["linked"].pop(a, None)          # a new machine of that name is linked again in this pass
                st["linked"].pop("owner-list:" + a, None)
        if "backups" not in done:
            try:
                from sbadminowner import backup_module
                backup_module().serve_deny(name, new_password=True)
                fed_log(st, f"{name} can't send backups here any more; the ones it sent are kept")
                done.append("backups")
            except ValueError:
                done.append("backups")             # it never sent any
            except Exception as e:  # noqa: BLE001 - tried again at the next sync
                print(f"forget {name}: backups: {e!r}", file=sys.stderr)
        if keys_gone and "connections" not in done:
            if f.get("ip"):
                run(["ss", "-K", "dst", f["ip"]], check=False, capture_output=True)
            done.append("connections")
        over = {*accounts, "backups", "connections"} <= set(done)
        with join_lock():
            book = book_load()
            if over or ("connections" in done and time.time() - float(f.get("at") or 0) > FORGET_TRIES_S):
                book["forget"].pop(k, None)
                fed_log(st, f"{name} is forgotten: no T3 links or sessions with it are left" if over else
                        f"{name}: T3 of {', '.join(sorted(set(accounts) - set(done)))} couldn't be asked to forget it")
            elif k in book["forget"]:
                book["forget"][k]["done"] = done
            book_save(book)


def fed_alone(cfg, st, friends):
    """The last other machine left: its keys leave the accounts here too (with one machine listed, fed-sync does nothing else)."""
    empty = {"keys": [], "ssh": [], "known_hosts": []}
    owner = sb.owner_account(cfg)
    removing = forget_waiting()
    applied = True
    for name in [n for n in friends] + ([owner.pw_name] if owner else []):
        if not removing and "keys:" + name not in st["applied"]:
            continue
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            st["applied"].pop("keys:" + name, None)
            continue
        if user_json(pw, ["apply"], empty, timeout=60).get("ok"):
            st["applied"].pop("keys:" + name, None)
        else:
            applied = False
    return applied


# ---------- every machine: telling the others that something changed ----------

def sync_here():
    """Another machine says there is news: fed-sync now, or once more right after the run that is going on. Never dropped: news that
    is missed here waits for the timer."""
    sync_again()
    fed_sync_soon()
    return {"ok": True}


def sync_again():
    """One more pass after the one that is running."""
    now = time.time()
    os.makedirs(os.path.dirname(SYNC_ASKED), exist_ok=True)
    with open(SYNC_ASKED, "w"):
        pass
    os.utime(SYNC_ASKED, (now, now))


def sync_pace():
    """Runs that others ask for start at least SYNC_GAP_S after the one before ended; what is asked meanwhile is one run."""
    try:
        wait = SYNC_GAP_S - (time.time() - os.path.getmtime(FED_STATE))
    except OSError:
        return
    if 0 < wait <= SYNC_GAP_S:
        _sync_sleep(wait)


def sync_asked_since(t):
    try:
        return os.path.getmtime(SYNC_ASKED) > t
    except OSError:
        return False


def nudge(cfg, names):
    """Ask these machines to sync now. One that is off, or runs an older version, finds out at its own next sync."""
    if names:
        on = power_online(cfg, fed_me(cfg))
        for n in names:
            if n in on:
                power_ask(cfg, n, "sync", timeout=5)


# ---------- how it is going ----------

def machine_gaps(cfg, name, now=None):
    now = now or time.time()
    st, boxes, me = fed_state(), sb.boxes(cfg), fed_me(cfg)
    docs = {p: d for p, d in st["docs"].items() if p in boxes}
    out = sbjoin.gaps(name, me, boxes, signers_keys(), machine_key(), roster_here(), docs, now, power_online(cfg, me))
    if out and out[0]["what"] in ("roster", "off") and out[0]["machine"] == name:
        return out
    owner = sb.owner_account(cfg)
    if owner and book_load()["machines"].get(name) and name in (st["applied"].get("owner-away") or []):
        out.append(sbjoin.gap("ssh", name, f"{owner.pw_name} can't sign in on {name} from {me} yet."))
    known = st["applied"].get("owner-t3") or {}
    if known.get(name):
        out.append(sbjoin.gap("t3", name, f"T3 on {me} isn't linked with T3 on {name} yet: {known[name]}"))
    if str(cfg.get("SUCCESSOR_WITNESS") or "").strip():
        reg = sb.read_json(REGISTERED, None)
        if isinstance(reg, dict) and reg.get(name) != sbjoin.short(signers_keys().get(name) or ""):
            out.append(sbjoin.gap("referee", name, f"The referee of the Successor rule doesn't know {name} yet.",
                                  f"On {me}: box successor setup"))
    return out


def roster_here():
    try:
        return json.loads((sb.read_json(FED_ROSTER, {}) or {}).get("doc") or "{}")
    except ValueError:
        return {}


STEP_WORDS = {
    "open": "Waiting for {n} to use its code.", "expired": "The code for {n} expired before it was used.",
    "cancelled": "The code for {n} was cancelled.", "removed": "{n} was removed.", "recording": "{n} is being added.",
    "linking": "{n} joined. The machines are linking with it.", "joined": "{n} joined, and nothing is missing.",
    "incomplete": "{n} joined, but something is missing.", "installing": "{n} showed its code and is being installed."}


def join_progress(cfg, name, j, now):
    """One new machine, for `box`, agents and the website: {name, state, message, steps, missing, ...}."""
    state, missing = j.get("state"), []
    if state == "open" and j.get("seen"):
        state = "installing"
    if state == "recorded":
        missing = machine_gaps(cfg, name, now)
        state = sbjoin.verdict(missing, float(j.get("at") or now), now)
    steps = [{"step": "code", "at": j.get("created"), "text": "The code was made."}]
    steps += [{"step": "check", "at": s["at"], "text": f"The installer showed the code, from {s['ip']}."} for s in j.get("seen") or []]
    if j.get("key"):
        steps.append({"step": "proved", "at": j.get("at"), "text": f"{name} proved the code and gave its key, from {j.get('ip')}."})
        doc = fed_state()["docs"].get(name)
        if isinstance(doc, dict):
            steps.append({"step": "reports", "at": doc.get("ts"), "text": f"{name} reports to this machine."})
    if state == "joined":
        steps.append({"step": "joined", "at": None, "text": "Every machine is linked with it, both ways."})
    warn = []
    if j.get("other"):
        warn.append(f"Another computer ({j['other']['ip']}) tried the same code afterwards and was refused. If {j.get('ip')} isn't "
                    f"{name}'s own address, remove {name}.")
    if (j.get("wrong") or {}).get("n"):
        warn.append(f"A wrong code was sent {j['wrong']['n']} time{'s' if j['wrong']['n'] > 1 else ''}, last from {j['wrong']['ip']}.")
    if len(j.get("seen") or []) > 1:
        warn.append("The code was shown from more than one address: "
                    + ", ".join(s["ip"] for s in j["seen"]) + ". That is normal when an installation was started again.")
    return {"name": name, "state": state, "message": STEP_WORDS.get(state, state).format(n=name), "steps": steps,
            "missing": missing, "warnings": warn, "expires": j.get("expires") if state in ("open", "installing") else None,
            "address": j.get("ip") or "", "waiting": state in ("open", "installing", "recording", "linking")}


def joins_status(cfg, name=""):
    """`box machines joining [NAME]`: codes that wait and machines that are joining; on a machine that is itself joining, how
    far it is. `box machines check [NAME]` is the same for any linked machine."""
    now = time.time()
    joins = joins_load()
    name = str(name or "").strip().lower()
    if name:
        if name not in joins:
            return {"ok": False, "error": f"No code was made for {name}."}
        return dict(join_progress(cfg, name, joins[name], now), ok=True)
    here = sb.read_json(JOIN_RESULT, None)
    return {"ok": True, "joining": [join_progress(cfg, n, j, now) for n, j in sorted(joins.items())], "removed": removals_view(cfg),
            "here": here if isinstance(here, dict) else None}


def removals_view(cfg):
    """Removed machines, with what is left to do and which machines still list them (they are off, or run an older version)."""
    boxes, me, docs = sb.boxes(cfg), fed_me(cfg), fed_state()["docs"]

    def still(name, p):
        links = sbjoin.clean_links((docs.get(p) or {}).get("links"))
        return links is None or name in links
    return [{"name": n, "at": r.get("at"), "told": bool(r.get("told")), "left": r.get("left") or [],
             "still_listed_on": sorted(p for p in boxes if p != me and still(n, p))}
            for n, r in sorted(book_load()["removals"].items()) if n not in boxes]


def machines_check(cfg, name=""):
    """`box machines check [NAME]`: is every machine linked with every other, both ways, and what is missing?"""
    if sbfed.role(cfg) != "primary":
        return {"ok": False, "error": not_the_main(cfg, "checked")}
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    name = str(name or "").strip().lower()
    if name and (name not in boxes or name == me):
        return {"ok": False, "error": f"{name} isn't one of the other machines."}
    out = {n: machine_gaps(cfg, n) for n in boxes if n != me and name in ("", n)}
    return {"ok": True, "complete": not any(out.values()), "machines": out}


# ---------- the new machine ----------

def join_start(cfg, by, req):
    """`box machines join` (and the installers, through `sharedbox-admin join-start`): keep the code; sharedbox-join.service does the
    rest, over restarts."""
    try:
        main_ip, code = sbjoin.read_code(req.get("code"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    me = str(req.get("name") or fed_me(cfg)).strip().lower()
    why = join_not_here(cfg, me)
    if why:
        return {"ok": False, "error": why}
    now = int(time.time())
    fed_init(cfg)
    sbfed.write_private(JOIN_FILE, sbfed.encode({"v": 1, "code": code, "name": me, "made": now}).decode())
    join_note("waiting", me, main_ip, "It asks the main machine now.")
    sb.log_event("machine_join_started", by, main=main_ip)
    run(["systemctl", "start", "--no-block", "sharedbox-join.service"], check=False, capture_output=True)
    return {"ok": True, "message": f"{me} joins by itself now, also after a restart. box machines joining shows how far it is."}


def join_not_here(cfg, me):
    """Why this machine can't join another group, or ""."""
    if not sbjoin.NAME_RE.fullmatch(me):
        return f"This machine's name ({me}) can't be used for linking: small letters, digits and dashes, at most 31."
    others = [n for n in sb.boxes(cfg) if n != fed_me(cfg)]
    if others:
        return f"This machine is linked with {', '.join(others)} already. Remove it there first."
    own = [n for n, r in sb.friend_users().items() if not r.get("home_box")] if sbfed.role(cfg) == "primary" else []
    if own:
        return (f"This machine has friends' accounts of its own ({', '.join(sorted(own)[:5])}). A machine that joins takes its accounts "
                "from the main machine, so it has to come without any.")
    fixed = sorted({"BOXES", "BOX_ROLE"} & set(sb.nix_settings()))
    if fixed:
        return (f"{' and '.join(fixed)} {'are' if len(fixed) > 1 else 'is'} fixed in this machine's NixOS configuration. Remove "
                "that from services.treehouse.settings in /etc/nixos/treehouse.nix and switch first.")
    return ""


def join_note(state, name, main, text):
    """What people may see on the new machine itself."""
    os.makedirs(os.path.dirname(JOIN_RESULT), exist_ok=True)
    sb.write_json(JOIN_RESULT, {"state": state, "name": name, "main": main, "text": text, "at": int(time.time())}, mode=0o644)


def join_file():
    d = sb.read_json(JOIN_FILE, None)
    try:
        ok = isinstance(d, dict) and sbjoin.NAME_RE.fullmatch(str(d.get("name"))) and sbjoin.read_code(d.get("code"))
    except ValueError:
        ok = None
    return d if ok else None


def join_end():
    """The code is used or given up: gone from this machine."""
    try:
        os.unlink(JOIN_FILE)
    except FileNotFoundError:
        pass


def join_run(cfg, a=None):
    """sharedbox-join.service: ask the main machine until it says yes or a final no. Only its own answer counts as either; anything
    else (it is off, someone else answers there) is waited out."""
    wait, started = TRY_S[0], False
    while True:
        f = join_file()
        if not f:
            join_end()        # nothing to do, or a file nobody can use
            return
        cfg = sb.load_config()
        name, main_ip = f["name"], sbjoin.read_code(f["code"])[0]
        made = float(f.get("made") or 0) or os.path.getmtime(JOIN_FILE)
        if time.time() - made > sbjoin.GIVE_UP_S:
            join_note("failed", name, main_ip, "The main machine never accepted the code. Make a new one there.")
            join_end()
            return
        if join_was_done(cfg, main_ip):
            return join_finish(name, book_load()["main"])
        why = join_not_here(cfg, name)
        if why:
            join_note("failed", name, main_ip, why)
            join_end()
            return
        ip = sb.tailscale_ip4()
        if not ip:
            why = "This machine isn't signed in to Tailscale yet."
        else:
            if not started:
                fed_init(cfg)
                started = True
            doc, why = sbjoin.ask("join", f["code"], name, ip, cfg.get("WEB_PORT", "8090"), key=machine_key(),
                                  host_key=machine_host_key(), key_path=FED_KEY, version=sbdistro.running_version({})[:40])
            if doc and doc.get("ok"):
                why = join_take(cfg, name, main_ip, doc)
                if not why:
                    return join_finish(name, doc["main"])
            elif doc:
                why = doc.get("error") or "it said no"
                if doc.get("final"):
                    join_note("failed", name, doc.get("main") or main_ip, f"{doc.get('main') or main_ip} said no: {why}.")
                    join_end()
                    return
            why = f"{main_ip}: {why}"
        join_note("waiting", name, main_ip, f"Not joined yet. {why} It tries again by itself.")
        _join_sleep(wait)
        wait = min(TRY_S[1], wait * 2)


def join_was_done(cfg, main_ip):
    """Stopped after joining, before the code was deleted?"""
    book = book_load()
    return bool(book.get("joined")) and sbfed.role(cfg) == "secondary" and sb.boxes(cfg).get(book.get("main") or "") == main_ip


def join_finish(name, main):
    join_note("joined", name, main, f"{name} joined {main}.")      # said before the code goes: a stop in between says it again
    join_end()
    sb.log_event("machine_join_done", None, main=main)
    join_first_syncs(main)


def join_take(cfg, name, main_ip, doc):
    """Take over what the main machine answered. Returns why not, or "". Can be repeated. Keys first, then the names."""
    lst, main = sbjoin.clean_list(doc.get("list")), str(doc.get("main") or "")
    m = (lst or {}).get("machines", {}).get(main) or {}
    mine = (lst or {}).get("machines", {}).get(name) or {}
    if not m or m["ip"] != main_ip or m["key"] != sbfed.key_id(sbfed.clean_key(doc.get("key")) or "- -") or main == name:
        return "its answer doesn't describe itself"
    if mine.get("key") != machine_key():
        return "its answer lists another key for this machine"
    signers_edit(keep=[], add={n: e["key"] for n, e in lst["machines"].items() if n != name})
    book_save({"main": main, "joined": int(time.time()), "removed": lst["removed"], "removals": {},
               "forget": book_load()["forget"], "machines": {n: e for n, e in lst["machines"].items() if e["at"]}})
    sb.set_config({"BOX_ROLE": "secondary", "SHARE_SETTINGS": "on", "JOIN_MODE": "closed",
                   "BOXES": " ".join(f"{n}={e['ip']}" for n, e in lst["machines"].items())})
    return ""


def join_first_syncs(main):
    """The first reports, now rather than within five minutes: until this machine has the main one's roster, then the main one is
    told, so whoever follows along there sees it."""
    for _ in range(20):
        run(["systemctl", "start", "sharedbox-fed.service"], check=False, capture_output=True)
        if main in fed_state()["docs"]:
            power_ask(sb.load_config(), main, "sync", timeout=10)
            return
        _join_sleep(10)


# ---------- requests ----------

def joining_action(cfg, by, req):
    """`box machines add|joining|cancel|remove|check|follow|owner-ssh|join` and the dashboard's buttons (the owner account only: who may ask was
    checked by the caller). None: not one of these."""
    op, name = str(req.get("op") or ""), str(req.get("box") or "")[:64]
    try:
        if op == "add":
            return machine_add(cfg, by, req)
        if op == "joining":
            return joins_status(cfg, name)
        if op == "cancel":
            return machine_cancel(cfg, by, name)
        if op == "remove-ask":
            return removal_preview(cfg, name)
        if op == "remove":
            return machine_remove(cfg, by, name)
        if op == "check":
            return machines_check(cfg, name)
        if op == "follow":
            return machine_follow(cfg, by, name)
        if op == "owner-ssh":
            return machine_owner_ssh(cfg, by, name, bool(req.get("on")))
        if op == "join":
            return join_start(cfg, by, req)
    except sb.LockedSetting as e:
        return {"ok": False, "error": str(e)}
    except TimeoutError:
        return {"ok": False, "error": "Another change to the machines is running. Try again in a minute."}
    return None


def removal_preview(cfg, name):
    """What to know before a machine is removed."""
    name = str(name or "").strip().lower()
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    why = not_the_main(cfg, "removed")
    if why or name not in boxes or name == me:
        return {"ok": False, "error": why or f"{name or 'That'} isn't one of the other machines."}
    keeps = backups_kept_on(cfg, name)
    lines = [f"{name} loses its access to the other machines, and they lose theirs to it. Accounts and files on {name} stay there."]
    if keeps:
        lines.append(f"{name} keeps the backups of {', '.join(keeps)}: choose another place for them.")
    docs = fed_state()["docs"]
    behind = sorted(n for n in boxes if n not in (name, me) and ((docs.get(n) or {}).get("list_from") or {}).get("main") == name)
    if behind:       # off since the main role moved: only the old main machine's own word moves them, and that ends here
        one = len(behind) == 1
        lines.append(f"{' and '.join(behind)} still {'follows' if one else 'follow'} {name} as the main machine. Turn {'it' if one else 'them'} on "
                     f"first and wait a few minutes. Otherwise {'it hears' if one else 'they hear'} nothing from {me} until somebody runs "
                     f"box machines follow {me} there.")
    return {"ok": True, "box": name, "online": name in power_online(cfg, me), "warnings": lines}


def cmd_join_run(cfg, a):
    join_run(cfg, a)


def cmd_join_start(cfg, a):
    """`sharedbox-admin join-start [--name N]`: the installers' way in; the code comes on stdin, never in the command line."""
    res = join_start(cfg, "installer", {"code": sys.stdin.readline().strip(), "name": a.name or socket.gethostname().split(".")[0]})
    print(res.get("message") or res.get("error"))
    if not res.get("ok"):
        sys.exit(1)
