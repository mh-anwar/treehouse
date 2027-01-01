"""Moving the main role to another machine (`box machines main NAME`; lib/sbfed.py)."""

import contextlib
import fcntl
import glob
import grp
import json
import os
import pwd
import re
import secrets
import shutil
import sys
import time

import sbcommon as sb
import sbdistro
import sbfed
import sbrecovery
import sbshared
from sbadmincore import (
    FED_KEY, FED_SIGNERS, account_lock, die, fed_me, fed_state, gate_delete, gate_dirs, handover_state, run,
    save_handover_state, save_registry, share_skill)
from sbadminpublic import tunnel_running
from sbadminaccounts import get_comment, set_comment
from sbadminpower import power_ask
from sbadminfed import FED_ROSTER, fed_log

# The old main machine (A) asks the new one (B) with a signed take-main request. B only checks and accepts it
# (well inside the web server's 60-second wait for root's answer), then a separate root job (`sharedbox-admin
# fed-take-main`, started with systemd-run) fetches the package, takes it and records how it went. A follows that
# with signed main-check requests and steps down only once B says it took this hand-over. On A, the hand-over itself
# is a job too (`fed-handover-job`), so the admin daemon stays free for everyone else while it runs.
#
# Crash safety: every step that changes something is journaled first in fed/handover-state.json (atomic writes),
# and handover_recover() (at every fed-sync, every main-check and before a new take-over) finishes or undoes what a
# kill, an out-of-memory stop or a reboot left half done:
#   B: "taking" (nothing changed yet) -> "applying" (backup folder + the list of everything it will add) -> "done"
#      (everything taken) -> role switched ("switched"). A dead job in "taking" or "applying" is undone and marked
#      failed; "done" without "switched" is rolled forward (the role is switched then).
#   A: "pending" -> "stepping" (B said done; the friends it took) -> done. "stepping" is redone until it finishes.

HANDOVER_FILE = os.path.join(sb.STATE_DIR, sbfed.HANDOVER_REL)

HANDOVER_RUN = os.path.join(sb.STATE_DIR, "fed", "handover-run.json")
HANDOVER_HISTORY = os.path.join(sb.STATE_DIR, "fed", "handover-history.json")
HANDOVER_ABANDONED = os.path.join(sb.STATE_DIR, "fed", "handover-abandoned.json")
RUN_STOPPED = ("The hand-over stopped before it finished (the machine may have restarted). box machines shows where "
               "things stand: if it had already asked the other machine, this machine settles it at its next sync.")
FED_LOCK = os.path.join(sb.STATE_DIR, "fed", ".lock")
HANDOVER_WAIT_S = 240     # how long the hand-over follows the take-over before it reports "not confirmed yet"
HANDOVER_POLL_S = 3
TAKE_ASK_S = 45           # the take-main request: below sharedbox-web's 60-second wait for root
JOB_GRACE_S = 60          # a job systemd-run just started may not show as running yet
HANDOVER_LEFT = ("Left to do by hand (box help machines): move the public site settings (with the owner T3 port, "
                 "or the owner can't open T3 through the public site), email and Telegram settings to {to} "
                 "now and run the installer on both machines (until then friends still sign in here, but invites "
                 "and sign-ups only work once the public site is on {to}); copy the friends' home folders and the "
                 "group servers' folders to {to}, start the friends' services there and stop them here, and start the "
                 "group servers there; check that the owner T3 runs "
                 "on {to}. Everyone's own files in ~/me stay here until they copy them: box me move. "
                 "To undo, run box machines main {me} on {to}: restoring the backups by hand leaves the "
                 "other machines' copies pointing at {to}.")
_sleep = time.sleep       # tests replace it


@contextlib.contextmanager
def fed_lock(wait=60):
    """One of fed-sync's roster write and account copying, a hand-over, and recovering from a half-done one, at a
    time (their role must not change under each other). Yields False when another held it for `wait` seconds. A
    process that dies releases it (flock), which is how recovery knows a job holding it is gone."""
    with os.fdopen(sb.open_lock(FED_LOCK), "r+") as f:
        deadline = time.time() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    yield False
                    return
                _sleep(0.5)
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def job_alive(unit):
    """Is the systemd-run job `unit` still running?"""
    if not unit:
        return False
    r = run(["systemctl", "is-active", "--quiet", unit], check=False, capture_output=True)
    return getattr(r, "returncode", 1) == 0


def start_job(unit, desc, sub):
    """Start `sharedbox-admin SUB` as a transient root unit; it reads what to do from its state file, never argv."""
    r = run(["systemd-run", "--quiet", "--collect", "--unit", unit, "--description", desc,
             sys.executable, "-I", os.path.join(sb.LIB_DIR, "sharedbox-admin"), sub],
            check=False, capture_output=True, text=True, timeout=30)
    return getattr(r, "returncode", 1) == 0


def roster_handover(hs):
    """What this machine's roster says about its last hand-over (never the secret id), "pending" while it runs."""
    if not sbfed.ID_RE.fullmatch(str(hs.get("hid") or "")):
        return None
    if hs.get("to") and (hs.get("pending") or hs.get("stepping")):  # still waiting: says so, so nobody re-homes yet
        return {"to": hs["to"], "at": int(hs.get("at") or 0), "id": sbfed.public_id(hs["hid"]), "pending": True}
    if hs.get("to") and hs.get("done"):   # a dropped hand-over keeps "to" too: it must not read as one that happened
        return {"to": hs["to"], "at": int(hs.get("at") or 0), "id": sbfed.public_id(hs["hid"])}
    if hs.get("from") and hs.get("state") == "done":
        return {"from": hs["from"], "at": int(hs.get("at") or 0), "id": sbfed.public_id(hs["hid"])}
    return None


def installed_commit():
    return sbdistro.running_version(sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {})


BACKUP_FILES = ("REGISTRY", "SHARED_JSON", "CONF_PATH")
BACKUPS_KEEP = 5          # hand-over backup folders kept (they hold the friends' emails; root only)
HISTORY_KEEP = 20         # hand-overs this machine took that it still recognises (public ids only)
ABANDONED_KEEP = 5        # hand-overs given up here that every sync still watches for (the other machine may come back)


def handover_backup(label):
    """Copies of what a hand-over changes, kept in fed/handover-backup-<time>-<label>/ (root only), for the owner to
    look at if something goes wrong; the undo itself works entry by entry from the journal. Only the newest
    BACKUPS_KEEP folders are kept."""
    fed = os.path.join(sb.STATE_DIR, "fed")
    d = os.path.join(fed, f"handover-backup-{time.strftime('%Y%m%d-%H%M%S')}-{label}")
    os.makedirs(d, mode=0o700, exist_ok=True)
    for src in [getattr(sb, k) for k in BACKUP_FILES] + [FED_ROSTER]:
        try:
            with open(src, "rb") as fi, open(os.path.join(d, os.path.basename(src)), "wb") as fo:
                fo.write(fi.read())
        except OSError:
            pass
    old = sorted((p for p in glob.glob(os.path.join(fed, "handover-backup-*")) if os.path.isdir(p)),
                 key=os.path.getmtime)
    for p in old[:-BACKUPS_KEEP]:
        if os.path.realpath(p) != os.path.realpath(d):
            shutil.rmtree(p, ignore_errors=True)
    return d


def fed_resign_roster(role, handover, home="", names=()):
    """Re-sign this machine's published roster with its new role at once, so no fed-sync has to run first."""
    try:
        doc = json.loads((sb.read_json(FED_ROSTER, {}) or {}).get("doc") or "")
    except (ValueError, TypeError):
        return False
    if not isinstance(doc, dict) or not isinstance(doc.get("users"), dict):
        return False
    doc.update(role=role, serial=max(int(doc.get("serial") or 0) + 1, time.time_ns() // 1_000_000),
               ts=int(time.time()))
    doc.pop("handover", None)
    h = sbfed.clean_handover(handover)
    if h:
        doc["handover"] = h
    for n in names:
        if isinstance(doc["users"].get(n), dict):
            doc["users"][n]["home"] = home
    sb.write_json(FED_ROSTER, sbfed.wire(doc, FED_KEY), mode=0o644)
    return True


def fed_sync_soon():
    """fed-sync now, in the background (the other machines learn the new roles within seconds)."""
    run(["systemctl", "start", "--no-block", "sharedbox-fed.service"], check=False, capture_output=True)


def followed_primaries(cfg, now):
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    return sbfed.primaries({p: d for p, d in fed_state()["docs"].items() if p in boxes and p != me}, now)


def skill_files(d):
    """A shared skill's files as `box skills share` sends them ({relpath: {text, exec}}), and the ones left out
    (not text)."""
    files, left_out = {}, []
    for root, _dirs, fnames in os.walk(d):
        for fn in fnames:
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, d)
            if rel == ".sharedbox.json" or os.path.islink(p):
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    files[rel] = {"text": f.read(sb.SKILL_MAX_BYTES + 1), "exec": os.access(p, os.X_OK)}
            except (OSError, UnicodeDecodeError):
                left_out.append(rel)
    return files, left_out


def skill_digest(files):
    """What identifies a skill's content (the undo removes a skill only if it is still the one it added)."""
    return sb.token_hash(json.dumps({k: [v.get("text"), bool(v.get("exec"))] for k, v in sorted(files.items())},
                                    sort_keys=True))


def users_digest(users):
    """{name: hash of the record}: what the package carried, to compare at step-down."""
    # "welcome" is cleared by the friend's first visit (the portal), not by anyone changing the account
    return {n: sb.token_hash(json.dumps({k: v for k, v in r.items() if k != "welcome"}, sort_keys=True))
            for n, r in (users or {}).items() if isinstance(r, dict)}


def handover_package(cfg, me, to, hid, now):
    """The signed package (full account records, group servers, the skills catalog, open invites), and the skill
    files left out of it (not text)."""
    reg = sb.registry()
    skills, left_out = {}, []
    try:
        names = sorted(os.listdir(sb.SKILLS_SHARED))
    except OSError:
        names = []
    for name in names:
        d = os.path.join(sb.SKILLS_SHARED, name)
        if not re.match(sb.SKILL_NAME_RE, name) or not os.path.isdir(d) or os.path.islink(d):
            continue
        files, out = skill_files(d)
        left_out += [f"{name}/{rel}" for rel in out]
        meta = sb.read_json(os.path.join(d, ".sharedbox.json"), {}) or {}
        skills[name] = {"by": str(meta.get("by") or "")[:32], "files": files}
    invites = {h: r for h, r in sb.gate_records("invites") if float(r.get("expires") or 0) > now}
    return sbfed.build_handover(me, to, reg.get("users") or {}, sbshared.registry(), skills, invites, now, hid), \
        left_out


def taking_over(hs):
    """B's take-over isn't settled yet (a job runs, or a crash left it half done)."""
    return bool(hs.get("from")) and (hs.get("state") in ("taking", "applying") or
                                     (hs.get("state") == "done" and not hs.get("switched")))


def handover_history():
    h = sb.read_json(HANDOVER_HISTORY, []) or []
    return [x for x in h if isinstance(x, dict)] if isinstance(h, list) else []


def main_check_here(cfg):
    """What the machine that hands over the main role needs to know about this one: before (role, version, the
    friend copies here and where they come from, which main machine it follows) and during (how the take-over
    it asked for is going, or that it finished one earlier: never the secret id, only its public form)."""
    handover_recover(cfg, wait=5)  # a take-over a crash left half done is settled first
    cfg = sb.load_config()
    hs = handover_state()
    reg = sb.registry().get("users") or {}
    out = {"ok": True, "machine": fed_me(cfg), "role": sbfed.role(cfg), "role_locked": "BOX_ROLE" in sb.nix_settings(),
           "commit": installed_commit(),
           "accounts": {n: r["uid"] for n, r in sb.friend_users().items()},
           "homes": {n: str((reg.get(n) or {}).get("home_box") or "") for n in reg},
           "follows": followed_primaries(cfg, time.time()), "pending": bool(hs.get("pending")),
           "completed": [{"id": str(x.get("id")), "from": str(x.get("from")), "taken": list(x.get("taken") or [])}
                         for x in handover_history()][-HISTORY_KEEP:]}
    if hs.get("from") and sbfed.ID_RE.fullmatch(str(hs.get("hid") or "")):
        state = hs.get("state") or ""
        if state == "done" and not hs.get("switched"):
            state = "applying"  # not finished until the role is switched too
        out["handover"] = {"from": hs["from"], "id": sbfed.public_id(hs["hid"]), "state": state,
                           "error": str(hs.get("error") or "")[:500], "started": int(hs.get("started") or 0),
                           "taken": list(hs.get("taken") or []), "notes": list(hs.get("notes") or [])[:20]}
    return out


def take_status(chk, pub):
    """The take-over B reports in a main-check answer for public id `pub`: the one it runs now, or one it finished
    earlier (B keeps those even after it handed the role on, or got it back)."""
    h = chk.get("handover") if isinstance(chk.get("handover"), dict) else {}
    if h.get("id") == pub:
        return h
    for c in chk.get("completed") or []:
        if isinstance(c, dict) and c.get("id") == pub:
            return {"id": pub, "state": "done", "taken": [n for n in c.get("taken") or [] if isinstance(n, str)]}
    return {}


def joining_known(to, name):
    """Has `to` taken over that `name` is linked now (its roster's links), or doesn't it say (an older version)?"""
    doc = fed_state()["docs"].get(to) or {}
    return to == name or not isinstance(doc.get("links"), dict) or name in doc["links"]


def handover_not_ready(cfg, me, to):
    """Why this machine can't start handing the main role to `to` now ("" = it can). --force skips none of it."""
    if cfg.get("SUCCESSOR_MODE") == "active":
        return "This main machine is under automatic permit control."
    boxes = sb.boxes(cfg)
    if len(boxes) < 2 or me not in boxes or not os.path.exists(FED_KEY):
        return "This machine isn't linked with other machines."
    if to not in boxes:
        return f"{to or 'That'} isn't one of your machines ({', '.join(boxes)})."
    if sbfed.role(cfg) != "primary":
        mains = followed_primaries(cfg, time.time())
        return "This machine isn't the main machine" + (f"; {mains[0]} is. Run it there." if len(mains) == 1 else ".")
    if to == me:
        return f"{me} is already the main machine."
    if "BOX_ROLE" in sb.nix_settings():
        return (f"{me}'s role is fixed by its NixOS configuration. Remove BOX_ROLE from services.treehouse.settings "
                "in /etc/nixos/treehouse.nix and switch first.")
    hs = handover_state()
    if hs.get("pending") or hs.get("stepping"):  # two hand-overs at once make two mains
        return (f"A hand-over to {hs.get('to')} isn't confirmed yet. This machine asks it at every sync (every 5 "
                "minutes); see box machines. If that machine is gone for good: box machines main --abandon.")
    if taking_over(hs):
        return "This machine is still settling the hand-over it took. Try again in a few minutes."
    joins = sb.read_json(os.path.join(sb.STATE_DIR, "fed", "joins.json"), {}) or {}     # lib/sbadminjoin.py
    now = time.time()
    for name, j in sorted(joins.items()):      # its code names this machine: it couldn't join the new main one with it
        if j.get("state") == "recording" or j.get("state") == "open" and float(j.get("expires") or 0) > now:
            return f"{name} is being added right now. Wait until it has joined, or cancel that first: box machines cancel {name}"
        if j.get("state") == "recorded" and not joining_known(to, name):
            return f"{to} doesn't know {name} yet, which joined a moment ago. Try again in a few minutes."
    for w in handover_abandoned():  # it may be a main machine: a second hand-over would make two
        return (f"{w.get('to')} hasn't answered yet about the hand-over given up here, and it may have taken over. "
                "Every sync asks it; once it answers, this machine can hand over again. See box machines.")
    return ""


def fed_handover(cfg, to, by, force=False):
    """On the main machine: hand the main role to `to` (see HELP.md, "machines"). Nothing changes here unless `to`
    says it took the package; if that can't be confirmed, this machine keeps asking at every fed-sync."""
    handover_recover(cfg, wait=30)
    cfg = sb.load_config()
    me, now = fed_me(cfg), time.time()
    to = str(to or "").strip().lower()
    why = handover_not_ready(cfg, me, to)
    if why:
        return {"ok": False, "error": why}
    chk = power_ask(cfg, to, "main-check", by=by, timeout=30)
    if not chk.get("ok"):
        err = str(chk.get("error") or "no answer").removeprefix(f"{to}: ")
        return {"ok": False, "error": f"Couldn't reach {to} ({err}). Nothing changed."}
    if chk.get("role") != "secondary":
        return {"ok": False, "error": f"{to} says it is a main machine too. Nothing changed. See box machines."}
    if chk.get("role_locked"):
        return {"ok": False, "error": f"{to}'s role is fixed by its NixOS configuration (remove BOX_ROLE from "
                                      "services.treehouse.settings in /etc/nixos/treehouse.nix and switch first). "
                                      "Nothing changed."}
    if chk.get("follows") != [me]:
        return {"ok": False, "error": f"{to} doesn't follow this machine as the main one (it follows "
                                      f"{', '.join(chk.get('follows') or []) or 'none'}). Nothing changed."}
    mine, theirs = installed_commit(), str(chk.get("commit") or "")
    if not force and not (mine and mine == theirs or sbrecovery.same_commit(mine, theirs)):  # --force skips only this check
        return {"ok": False, "error": f"{to} runs another treehouse version ({theirs[:12] or 'unknown'}; this machine "
                                      f"{mine[:12] or 'unknown'}). Update both to the same version first. Nothing "
                                      "changed."}
    accounts = chk.get("accounts") if isinstance(chk.get("accounts"), dict) else {}
    homes = chk.get("homes") if isinstance(chk.get("homes"), dict) else {}
    lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
    peers = fed_state()["docs"]
    my_doc = json.loads((sb.read_json(FED_ROSTER, {}) or {}).get("doc") or "{}") if os.path.exists(FED_ROSTER) else None
    _, _, _, problems = sbfed.merge_handover(sb.registry().get("users") or {},
                                             {n: {"home_box": homes.get(n) or None} for n in accounts},
                                             accounts, lo, hi, me, peers=peers, frm_doc=my_doc)
    if problems:
        return {"ok": False, "error": f"{to} can't take over yet: " + "; ".join(problems[:5]) + ". Nothing changed."}
    hid = secrets.token_hex(16)
    pub = sbfed.public_id(hid)
    with fed_lock(90) as got:
        if not got:
            return {"ok": False, "error": "This machine is busy syncing with the others. Try again in a minute."}
        why = handover_not_ready(sb.load_config(), me, to)  # a second hand-over may have started while this checked
        if why:
            return {"ok": False, "error": why}
        before = handover_state()
        try:  # no account changes between the package and the pending mark (from then on they are refused)
            with account_lock(wait=120):
                doc, left_out = handover_package(cfg, me, to, hid, now)
                save_handover_state({"to": to, "at": doc["ts"], "hid": hid, "pending": True, "started": int(now),
                                     "invites": sorted(doc["invites"]), "left_out": left_out[:50],
                                     "users": users_digest(doc["users"])})
        except TimeoutError:
            return {"ok": False, "error": "This machine is busy changing accounts. Try again in a minute. Nothing "
                                          "changed."}
        w = sbfed.wire(doc, FED_KEY)
        try:
            gid = grp.getgrnam(cfg["SERVICE_USER"]).gr_gid
        except KeyError:
            gid = 0
        sb.write_json(HANDOVER_FILE, w, mode=0o640, owner=(0, gid))
        try:
            # from here `to` may have the request (an answer can be lost): --abandon then needs its own word
            save_handover_state(dict(handover_state(), asked=int(time.time())))
            res = power_ask(cfg, to, "take-main", {"id": hid}, by, timeout=TAKE_ASK_S)
            if res.get("refused"):
                save_handover_state(before)
                err = str(res.get("error") or "no reason").removeprefix(f"{to}: ")
                return {"ok": False, "error": f"{to} didn't take over: {err}. Nothing changed: {me} is still the "
                                              "main machine."}
            if res.get("ok"):
                save_handover_state(dict(handover_state(), accepted=int(time.time())))
            deadline = time.time() + HANDOVER_WAIT_S
            h = {}
            while time.time() < deadline:
                chk = power_ask(cfg, to, "main-check", by=by, timeout=20)
                h = take_status(chk, pub) if chk.get("ok") else {}
                if h.get("state") in ("done", "failed"):
                    break
                _sleep(HANDOVER_POLL_S)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(HANDOVER_FILE)
        if h.get("state") == "done":
            return fed_step_down(cfg, to, [n for n in h.get("taken") or [] if isinstance(n, str)], by,
                                 notes=[str(x)[:300] for x in h.get("notes") or []][:20])
        if h.get("state") == "failed":
            save_handover_state(before)
            return {"ok": False, "error": f"{to} didn't take over: {h.get('error') or 'no reason'}. Nothing changed: "
                                          f"{me} is still the main machine."}
        sb.log_event("main_handover_unconfirmed", by, to=to)
        return {"ok": False, "unconfirmed": True,
                "error": f"{to} hasn't confirmed the take-over yet. {me} stays the main machine and asks {to} at "
                         f"every sync (every 5 minutes): if {to} took over, {me} becomes a secondary by itself; if it "
                         "didn't, nothing changes. box machines shows which."}


def fed_step_down(cfg, to, taken, by, notes=()):
    """This machine handed the main role to `to`, which took the friends in `taken`: their copies here now come
    from `to`, the invites that moved there are gone here, and this machine becomes a secondary. Journaled
    ("stepping") before the first change and idempotent, so a crash part way is finished by handover_recover.
    Called with the fed lock held. An account that changed here after the package was made (only possible by
    hand: account changes are refused meanwhile) is named in the result; `to` has the version from the package."""
    me, now = fed_me(cfg), int(time.time())
    hs = handover_state()
    if not hs.get("stepping"):
        with account_lock():
            reg = sb.registry()
            now_digest, sent = users_digest(reg.get("users") or {}), hs.get("users")
            changed = sorted(n for n in set(now_digest) | set(sent or {})
                             if isinstance(sent, dict) and now_digest.get(n) != sent.get(n))
        backup = handover_backup(f"handed-to-{to}")
        hs = dict(hs, stepping=True, pending=True, taken=list(taken), notes=list(notes), backup=backup,
                  changed_since=changed)
        save_handover_state(hs)
    taken, notes = list(hs.get("taken") or []), list(hs.get("notes") or [])
    with account_lock():
        reg = sb.registry()
        changed = False
        for n in taken:
            if isinstance(reg["users"].get(n), dict) and reg["users"][n].get("home_box") != to:
                reg["users"][n]["home_box"] = to
                changed = True
        if changed:
            save_registry(reg)
        for n in taken:
            if isinstance(reg["users"].get(n), dict) and get_comment(n) != f"sharedbox copy from {to}":
                set_comment(n, f"sharedbox copy from {to}")
    moved = set(hs.get("invites") or [])  # they live on `to` now: a later hand-back must not bring old ones back
    gate_delete("invites", lambda h, r: h in moved)
    left_out = list(hs.get("left_out") or [])
    if left_out:
        notes.append("skill files that aren't text stayed here (copy them by hand): " + ", ".join(left_out)[:300])
    if hs.get("changed_since"):
        notes.append(f"accounts changed here after {to} took its copy (check them on {to}): "
                     + ", ".join(hs["changed_since"])[:300])
        sb.log_event("main_handover_changed_since", by, to=to, names=hs["changed_since"][:20])
    sb.set_config({"BOX_ROLE": "secondary"})
    done = {"to": to, "at": int(hs.get("at") or now), "hid": hs.get("hid"), "taken": taken, "done": now,
            "backup": hs.get("backup"), "notes": [str(n)[:400] for n in notes][:20],
            "changed_since": list(hs.get("changed_since") or [])[:50]}
    save_handover_state(done)
    fed_resign_roster("secondary", roster_handover(done), to, taken)
    fed_sync_soon()
    sb.log_event("main_handed_over", by, to=to, friends=len(taken))
    msg = (f"{to} is the main machine now and {me} is a secondary. {len(taken)} friend account(s) now have their "
           f"home on {to}, with their emails, the group servers, the shared skills and open invites. The other "
           f"machines follow {to} within 5 minutes. " + HANDOVER_LEFT.format(to=to, me=me))
    if tunnel_running():
        msg += f" This machine still runs the public site: move it to {to} now."
    return {"ok": True, "message": msg, "taken": taken, "notes": notes}


def fed_take_main(cfg, frm, args, by):
    """On the machine asked to become the main one (signed take-main request from `frm`): check, record it and
    start the take-over job; answer at once (the job may take longer than the web server waits)."""
    def refuse(msg):
        return {"ok": False, "refused": True, "error": msg}

    if cfg.get("SUCCESSOR_MODE") == "active":
        return refuse("This machine is under automatic permit control.")
    hid = str(args.get("id") or "")
    if not sbfed.ID_RE.fullmatch(hid):
        return refuse("not a hand-over request")
    handover_recover(cfg, wait=5)  # settle a take-over a crash left half done before starting another
    cfg = sb.load_config()
    me, now = fed_me(cfg), time.time()
    if sbfed.role(cfg) == "primary":
        return refuse(f"{me} is a main machine already")
    if "BOX_ROLE" in sb.nix_settings():
        return refuse(f"{me}'s role is fixed by its NixOS configuration")
    if followed_primaries(cfg, now) != [frm]:
        return refuse(f"{me} doesn't follow {frm} as the main machine")
    hs = handover_state()
    if taking_over(hs):  # a job may still be running (even a slow one): never two at once
        return refuse(f"{me} is taking over from {hs.get('from')} already")
    if hs.get("pending") or hs.get("stepping"):
        return refuse(f"{me} is handing over itself")
    unit = f"sharedbox-take-main-{int(now)}"
    save_handover_state({"from": frm, "hid": hid, "state": "taking", "started": int(now), "by": by, "unit": unit})
    if not start_job(unit, f"treehouse: becoming the main machine (from {frm})", "fed-take-main"):
        save_handover_state(dict(handover_state(), state="failed", error="couldn't start the job"))
        return refuse(f"{me} couldn't start taking over")
    return {"ok": True, "accepted": True, "machine": me}


def cmd_fed_take_main(cfg, a):
    """The take-over job (started by fed_take_main): reads what to do from the hand-over state, never argv."""
    res = fed_take_main_run(cfg)
    print(json.dumps(res))


def take_plan(doc, local, records, taken, frm):
    """Everything the take-over will change here, written down before the first change so a crash part way can be
    undone entry by entry: the account records it changes (old and new), the comments (old text), and the group
    servers, skills (with a digest of their content) and invites it adds. Only what isn't here yet is added."""
    have = sbshared.registry()
    users = {n: {"old": local.get(n), "new": records[n]} for n in sorted(records) if records[n] != local.get(n)}
    units = sorted(n for n, r in doc["shared"].items()
                   if sbshared.NAME_RE.match(str(n)) and isinstance(r, dict) and n not in have)
    skills = {n: skill_digest(sk.get("files") or {}) for n, sk in sorted(doc["skills"].items())
              if isinstance(sk, dict) and re.match(sb.SKILL_NAME_RE, str(n))
              and not os.path.exists(os.path.join(sb.SKILLS_SHARED, str(n)))}
    invites = sorted(h for h, rec in doc["invites"].items()
                     if re.fullmatch(r"[0-9a-f]{64}", str(h)) and isinstance(rec, dict) and rec.get("hash") == h
                     and not os.path.exists(sb.gate_path("invites", h)))
    return {"users": users, "comments": {n: get_comment(n) for n in taken}, "units": units,
            "marker": f"{frm} (hand-over)", "skills": skills, "invites": invites}


def fed_take_main_run(cfg):
    """Fetch the package, check it, take its records and become the main machine. Journaled: "applying" (with the
    plan) before the first change, "done" before the role switch. An error undoes it at once; a crash is undone
    (or, once done, finished) by handover_recover. Account records change under the account lock, entry by entry,
    so a friend who signs up or changes meanwhile is kept."""
    hs = handover_state()
    if hs.get("state") != "taking" or not sbfed.ID_RE.fullmatch(str(hs.get("hid") or "")):
        return {"ok": False, "error": "nothing to take"}
    frm, hid = hs["from"], hs["hid"]

    def finish(state, **kw):
        cur = handover_state()
        if cur.get("hid") != hid or cur.get("state") not in ("taking", "applying"):
            return {"ok": False, "error": "this take-over was settled meanwhile"}  # never over another one's state
        save_handover_state(dict(cur, state=state, ended=int(time.time()), **kw))
        if state == "failed":
            sb.log_event("main_take_failed", hs.get("by"), frm=frm, error=str(kw.get("error"))[:200])
        return {"ok": state == "done", **kw}

    cfg = sb.load_config()
    boxes, me = sb.boxes(cfg), fed_me(cfg)
    with fed_lock(300) as got:
        if not got:
            return finish("failed", error=f"{me} was busy syncing with the others; try again in a minute")
        cur = handover_state()
        if cur.get("hid") != hid or cur.get("state") != "taking":
            return {"ok": False, "error": "nothing to take"}
        now = time.time()
        if sbfed.role(cfg) == "primary" or followed_primaries(cfg, now) != [frm]:
            return finish("failed", error=f"{me} no longer follows {frm} as the main machine")
        if "BOX_ROLE" in sb.nix_settings():
            return finish("failed", error=f"{me}'s role is fixed by its NixOS configuration")
        w, why = sbfed.fetch_handover(boxes.get(frm, ""), cfg.get("WEB_PORT", "8090"), hid)
        doc = None
        if w is not None:
            doc, why = sbfed.unwire(w, FED_SIGNERS, frm, max_bytes=sbfed.HANDOVER_MAX_BYTES)
        if doc is None:
            return finish("failed", error=f"couldn't get the package from {frm}: {why}")
        ok, why = sbfed.check_handover(doc, frm, me, now, hid)
        if not ok:
            return finish("failed", error=why)
        handover_backup(f"took-from-{frm}")
        notes, plan = [], None
        try:
            with account_lock(wait=300):
                reg = sb.registry()
                local = {n: r for n, r in (reg.get("users") or {}).items() if isinstance(r, dict)}
                passwd = {p.pw_name: p.pw_uid for p in pwd.getpwall()}
                lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
                peers = fed_state()["docs"]
                records, taken, skipped, problems = sbfed.merge_handover(
                    doc["users"], local, passwd, lo, hi, frm, peers=peers, frm_doc=peers.get(frm))
                if problems:
                    return finish("failed", error="; ".join(problems[:5]))
                plan = take_plan(doc, local, records, taken, frm)
                save_handover_state(dict(cur, state="applying", plan=plan, at=int(doc["ts"]), taken=taken,
                                         skipped=skipped))
                for n, ch in plan["users"].items():
                    reg["users"][n] = ch["new"]
                save_registry(reg)
                for n in taken:
                    set_comment(n, "sharedbox")
            _added, more = sbshared.adopt(cfg, {n: doc["shared"][n] for n in plan["units"]}, by=plan["marker"])
            notes += more
            for name in plan["skills"]:
                sk = doc["skills"][name]
                r = share_skill({"action": "share-skill", "name": name, "files": sk.get("files")},
                                str(sk.get("by") or "hand-over")[:32])
                if not r.get("ok"):
                    notes.append(f"skill {name}: {r.get('error')}")
            gid = gate_dirs()
            for h in plan["invites"]:
                rec = doc["invites"][h]
                if float(rec.get("expires") or 0) > now:
                    sb.write_json(sb.gate_path("invites", h), rec, mode=0o640, owner=(0, gid))
            if skipped:
                notes.append(f"friends that stay on {frm} (suspended and never copied here): {', '.join(skipped)[:200]}")
            save_handover_state(dict(handover_state(), state="done", notes=notes, ended=int(time.time())))
        except Exception as e:  # noqa: BLE001 - whatever broke, this machine goes back to how it was
            if plan is not None:
                handover_undo(plan)
            return finish("failed", error=f"{me} couldn't finish taking over and put everything back ({e})")
        take_switch(me)
    fed_sync_soon()
    sb.log_event("main_taken", hs.get("by"), frm=frm, friends=len(taken), skipped=len(skipped))
    return {"ok": True, "taken": taken, "skipped": skipped, "notes": notes}


def take_switch(me):
    """The last step of a take-over ("done" is already recorded): this machine becomes the main one, and remembers
    the hand-over (public id) so the old main machine can still confirm it later. Idempotent."""
    try:
        sb.set_config({"BOX_ROLE": "primary"})
    except sb.LockedSetting as e:
        hs = handover_state()
        if hs.get("from"):
            save_handover_state(dict(hs, state="failed", error=str(e), ended=int(time.time())))
        raise
    hs = handover_state()
    pub = sbfed.public_id(hs.get("hid"))
    hist = [x for x in handover_history() if x.get("id") != pub]
    hist.append({"id": pub, "from": hs.get("from"), "taken": list(hs.get("taken") or []), "at": hs.get("at"),
                 "done": int(time.time())})
    sb.write_json(HANDOVER_HISTORY, hist[-HISTORY_KEEP:], mode=0o600)
    hs = dict(hs, switched=int(time.time()))
    save_handover_state(hs)
    fed_resign_roster("primary", roster_handover(hs), me, hs.get("taken") or [])


def handover_undo(plan):
    """Undo a take-over that failed or died half way, entry by entry from its plan, keeping whatever else changed
    meanwhile: an account record only if it is still the one the take-over wrote, a comment only if it is still
    "sharedbox", a group server only if it is still the hand-over's (sbshared.forget_adopted), a skill only if its
    content is still the package's. Idempotent."""
    with account_lock(wait=300):
        reg = sb.registry()
        changed = False
        for n, ch in (plan.get("users") or {}).items():
            if not isinstance(ch, dict) or reg["users"].get(n) != ch.get("new"):
                continue
            if ch.get("old") is None:
                reg["users"].pop(n, None)
            else:
                reg["users"][n] = ch["old"]
            changed = True
        if changed:
            save_registry(reg)
        for n, old in (plan.get("comments") or {}).items():
            if old is not None and get_comment(n) == "sharedbox" and old != "sharedbox":
                set_comment(n, old)
    if plan.get("units"):
        sbshared.forget_adopted(plan["units"], plan.get("marker") or "")
    for name, digest in (plan.get("skills") or {}).items():
        d = os.path.join(sb.SKILLS_SHARED, str(name))
        if re.match(sb.SKILL_NAME_RE, str(name)) and os.path.isdir(d) and not os.path.islink(d) \
                and skill_digest(skill_files(d)[0]) == digest:
            shutil.rmtree(d, ignore_errors=True)
        # a copy share_skill was still writing when the job died: the hand-over's (same content) or a minute old
        for tmp in glob.glob(os.path.join(sb.SKILLS_SHARED, f".{glob.escape(str(name))}.*")) \
                if re.match(sb.SKILL_NAME_RE, str(name)) else []:
            with contextlib.suppress(OSError):
                got = {k: v for k, v in skill_files(tmp)[0].items() if not os.path.basename(k).startswith(".tmp-")}
                if os.path.isdir(tmp) and not os.path.islink(tmp) and (
                        skill_digest(got) == digest or time.time() - os.lstat(tmp).st_mtime > 60):
                    shutil.rmtree(tmp, ignore_errors=True)
    for h in plan.get("invites") or []:
        if re.fullmatch(r"[0-9a-f]{64}", str(h)):
            with contextlib.suppress(OSError):
                os.unlink(sb.gate_path("invites", h))


def clear_stale_run():
    """A hand-over job (box machines main) that died, e.g. in a reboot: its run file no longer says running."""
    cur = handover_run()
    if cur.get("state") == "running" and not job_alive(cur.get("unit")) and \
            time.time() - float(cur.get("started") or 0) > JOB_GRACE_S:
        sb.write_json(HANDOVER_RUN, dict(cur, state="finished", ended=int(time.time()), result={
            "ok": False, "error": RUN_STOPPED}), mode=0o600)


def handover_recover(cfg, wait=60):
    """Finish or undo what a hand-over left half done (a kill, an out-of-memory stop, a reboot), from its journal.
    Runs at every fed-sync, every main-check and before a new hand-over; does nothing while a job still runs."""
    clear_stale_run()
    hs = handover_state()
    if not (taking_over(hs) or hs.get("stepping")):
        return ""
    with fed_lock(wait) as got:
        if not got:  # a hand-over job (or a sync) holds it: nothing to recover now
            return ""
        hs = handover_state()  # under the lock: a job holding it would have finished or died
        me = fed_me(cfg)
        if hs.get("stepping") and hs.get("to"):
            fed_step_down(sb.load_config(), hs["to"], hs.get("taken") or [], "recovery")
            return "stepped down"
        if not hs.get("from"):
            return ""
        state, role = hs.get("state"), sbfed.role(sb.load_config())
        if state == "done" and not hs.get("switched"):
            take_switch(me)
            fed_sync_soon()
            return "switched"
        if state in ("taking", "applying") and role == "primary":  # the role switched by hand meanwhile: keep it
            save_handover_state(dict(hs, state="done", switched=int(time.time()),
                                     notes=list(hs.get("notes") or []) + ["finished after a restart"]))
            return "switched"
        if state == "taking":
            if job_alive(hs.get("unit")) or time.time() - float(hs.get("started") or 0) < JOB_GRACE_S:
                return ""  # still running (maybe waiting for this lock), or only just started
            save_handover_state(dict(hs, state="failed", error="the take-over stopped before it began (the machine "
                                                               "may have restarted)", ended=int(time.time())))
            return "failed"
        if state == "applying":  # its job held the lock while applying: it is gone
            handover_undo(hs.get("plan") or {})
            save_handover_state(dict(hs, state="failed", ended=int(time.time()),
                                     error="the take-over stopped half way (the machine may have restarted) and was "
                                           "undone"))
            sb.log_event("main_take_failed", hs.get("by"), frm=hs.get("from"), error="stopped half way; undone")
            return "undone"
    return ""


def fed_finish_handover(cfg, st, me, now, friends):
    """A hand-over this machine started that isn't confirmed yet (fed-sync, with nothing else holding the fed lock).
    Asks the new machine (main-check); its roster is the fallback when it can't be asked. Steps down when it took
    this hand-over (now or earlier: it remembers the ones it finished); drops the hand-over only when it says it
    failed, or that it has no record of it and is still a secondary (then the take-main never reached it). Never
    drops it without an answer. Returns the role now."""
    with fed_lock(30) as got:
        if not got:  # a hand-over is running right now
            return sbfed.role(sb.load_config())
        hs = handover_state()
        if not hs.get("pending") or hs.get("stepping"):
            return sbfed.role(sb.load_config())
        with contextlib.suppress(OSError):  # nobody waits for the package now (the waiting one holds this lock)
            os.unlink(HANDOVER_FILE)
        to, pub = hs.get("to"), sbfed.public_id(hs.get("hid"))
        chk = power_ask(cfg, to, "main-check", by="fed-sync", timeout=20)
        h = take_status(chk, pub) if chk.get("ok") else {}
        taken = None
        if h.get("state") == "done":
            taken = [n for n in h.get("taken") or [] if isinstance(n, str)]
        elif not chk.get("ok"):
            d = st["docs"].get(to)
            rh = (d or {}).get("handover") or {}
            if sbfed.fresh(d, now) and d.get("role") == "primary" and rh.get("from") == me and rh.get("id") == pub:
                taken = [n for n, u in (d.get("users") or {}).items() if isinstance(u, dict) and u.get("home") == to
                         and (friends.get(n) or {}).get("uid") == u.get("uid")]
        if taken is not None:
            res = fed_step_down(sb.load_config(), to, taken, "fed-sync")
            fed_log(st, f"{to} took the main role (it confirmed): this machine is a secondary now")
            for n in res.get("notes") or []:  # nobody waits for the result here: the log and box machines keep them
                fed_log(st, n)
            return "secondary"
        never = chk.get("ok") and not h and chk.get("role") == "secondary"
        if h.get("state") == "failed" or never:
            save_handover_state({k: v for k, v in hs.items() if k != "pending"} | {"dropped": int(now)})
            fed_log(st, f"{to} didn't take the main role ({h.get('error') or 'it has no record of the request'}): "
                        "this machine stays the main one")
        elif now - float(hs.get("started") or hs.get("at") or 0) > sbfed.HANDOVER_PENDING_S and \
                st["applied"].get("handover-stuck") != hs.get("hid"):
            st["applied"]["handover-stuck"] = hs.get("hid")
            if not chk.get("ok"):
                why = f"{to} can't be reached: {chk.get('error') or 'no answer'}"
            elif h:
                why = f"{to} is still taking over"
            else:
                why = f"{to} is a main machine without a record of this hand-over"
            fed_log(st, f"the hand-over to {to} is still not confirmed after an hour ({why}); see box machines")
        return sbfed.role(sb.load_config())


def handover_abandoned():
    h = sb.read_json(HANDOVER_ABANDONED, []) or []
    return [x for x in h if isinstance(x, dict) and sbfed.ID_RE.fullmatch(str(x.get("hid") or ""))] \
        if isinstance(h, list) else []


def machines_abandon(cfg, by, force=False, name=""):
    """`box machines main --abandon` (owner): give up a hand-over whose new machine is gone for good, so this one
    stays the main machine and can hand over again. Without force it needs proof the new machine didn't take over:
    its own answer (failed, or no record while a secondary), or, if the take-main was never sent, a roster of it from
    after the hand-over started showing a secondary without it. force (the new machine is gone for good) skips the
    proof, never an answer or roster saying it took over; it names the machine (box asks for a yes first). Unless the
    new machine answered, every sync keeps asking (fed_watch_abandoned): if it turns up having taken over, this
    machine steps down then. With no hand-over waiting, force + name forgets such a watched one (no new hand-over
    starts while one is unanswered)."""
    with fed_lock(30) as got:
        if not got:
            return {"ok": False, "error": "This machine is busy with a hand-over or a sync. Try again in a minute."}
        cfg = sb.load_config()
        hs, me, now = handover_state(), fed_me(cfg), time.time()
        name = str(name or "").strip().lower()
        if not hs.get("pending"):
            watched = [w for w in handover_abandoned() if w.get("to") == name]
            if force and watched:  # only while it can't be asked: if it answers, the next sync settles it
                chk = power_ask(cfg, name, "main-check", by=by, timeout=20)
                d = fed_state()["docs"].get(name) or {}
                rh = d.get("handover") or {}
                took = d.get("role") == "primary" or any(
                    rh.get("from") == me and rh.get("id") == sbfed.public_id(w["hid"]) for w in watched)
                if chk.get("ok") or took:
                    return {"ok": False, "error": f"{name} answers, or its last roster shows it took the main role, "
                                                  "so the next sync settles it with its answer. Nothing changed."}
                sb.write_json(HANDOVER_ABANDONED, [w for w in handover_abandoned() if w.get("to") != name], mode=0o600)
                sb.log_event("main_handover_abandoned_forgotten", by, to=name)
                return {"ok": True, "message": f"This machine no longer asks {name} about the hand-over given up "
                                               f"earlier. If {name} took over after all, two machines say they are "
                                               "the main one, and the others stay with the one they know."}
            return {"ok": False, "error": "No hand-over is waiting here."}
        if hs.get("stepping"):
            return {"ok": False, "error": f"{hs.get('to')} took over; this machine is finishing stepping down."}
        to, pub = hs.get("to"), sbfed.public_id(hs.get("hid"))
        started = float(hs.get("started") or hs.get("at") or 0)
        if force and name != to:
            return {"ok": False, "error": f"Name the machine the hand-over went to ({to}). Nothing changed."}
        chk = power_ask(cfg, to, "main-check", by=by, timeout=20)
        h = take_status(chk, pub) if chk.get("ok") else {}
        if chk.get("ok"):
            if not (h.get("state") == "failed" or (not h and chk.get("role") == "secondary")):
                return {"ok": False, "error": f"{to} answers and is a main machine or has this hand-over, so it may "
                                              "have taken over. Nothing changed; the next sync settles it."}
        else:
            d = fed_state()["docs"].get(to) or {}
            rh = d.get("handover") or {}
            if d.get("role") == "primary" or (rh.get("from") == me and rh.get("id") == pub):
                return {"ok": False, "error": f"{to} can't be reached, and its last roster shows it as a main machine "
                                              "or as having this hand-over. Nothing changed."}
            if not force and (hs.get("asked") or hs.get("accepted")):
                return {"ok": False, "error": f"{to} can't be reached, and it was asked to take over, so it may be the "
                                              "main machine now. Nothing changed; the next sync settles it once "
                                              f"{to} answers."}
            if not force and int(d.get("ts") or 0) <= started:  # a roster from before it proves nothing
                return {"ok": False, "error": f"{to} can't be reached and nothing from it arrived since the hand-over "
                                              "started, so it may have taken over. Nothing changed."}
        if not chk.get("ok"):  # its own answer settles it; otherwise it stays watched until it answers
            watch = handover_abandoned()[-(ABANDONED_KEEP - 1):] + [
                {k: hs[k] for k in ("to", "hid", "at", "started", "users", "invites", "left_out") if k in hs}
                | {"abandoned": int(now), "by": by, "forced": bool(force)}]
            sb.write_json(HANDOVER_ABANDONED, watch, mode=0o600)
        save_handover_state({"abandoned": int(now), "by": by})  # no "to": rosters stop saying it is handed over
        with contextlib.suppress(OSError):
            os.unlink(HANDOVER_FILE)
        sb.log_event("main_handover_abandoned", by, to=to, forced=bool(force))
        if chk.get("ok"):
            return {"ok": True, "message": f"The hand-over to {to} is given up ({to} says it didn't take over). {me} "
                                           "stays the main machine and can hand over again."}
        return {"ok": True, "message": f"The hand-over to {to} is given up. {me} stays the main machine. Every sync "
                                       f"asks {to} about it: if it took over after all, this machine steps down then, "
                                       f"and account changes made here meanwhile have to be redone on {to}. No new "
                                       f"hand-over starts until {to} answers."}


def fed_watch_abandoned(cfg, st, me, now, friends):
    """Each fed-sync: a hand-over given up here (--abandon) whose new machine turns up having taken it (its
    main-check, or its roster when it can't be asked) is completed: this machine steps down, loudly, since two main
    machines would leave every other machine following neither. One it says it never took is forgotten."""
    watch = handover_abandoned()
    if not watch:
        return sbfed.role(sb.load_config())
    with fed_lock(30) as got:
        if not got:
            return sbfed.role(sb.load_config())
        keep = []
        for w in handover_abandoned():
            to, pub = w.get("to"), sbfed.public_id(w["hid"])
            chk = power_ask(cfg, to, "main-check", by="fed-sync", timeout=20)
            h = take_status(chk, pub) if chk.get("ok") else {}
            taken = None
            if h.get("state") == "done":
                taken = [n for n in h.get("taken") or [] if isinstance(n, str)]
            elif not chk.get("ok"):
                d = st["docs"].get(to)
                rh = (d or {}).get("handover") or {}
                if sbfed.fresh(d, now) and d.get("role") == "primary" and rh.get("from") == me and rh.get("id") == pub:
                    taken = [n for n, u in (d.get("users") or {}).items() if isinstance(u, dict)
                             and u.get("home") == to and (friends.get(n) or {}).get("uid") == u.get("uid")]
            if taken is None:
                if chk.get("ok") and (h.get("state") == "failed" or (not h and chk.get("role") == "secondary")):
                    continue  # it never took it: nothing left to watch
                keep.append(w)
                continue
            hs = handover_state()
            if sbfed.role(sb.load_config()) != "primary" or hs.get("pending") or hs.get("stepping"):
                keep.append(w)  # kept until this machine can settle it: it stays a reason to start no hand-over
                if st["applied"].get("abandoned-taken") != w["hid"]:
                    st["applied"]["abandoned-taken"] = w["hid"]
                    fed_log(st, f"{to} took the main role after all, from the hand-over given up here, but this "
                                "machine isn't the main one any more: see box machines")
                    sb.log_event("main_handover_abandoned_but_taken", "fed-sync", to=to, stepped_down=False)
                continue
            save_handover_state({k: w[k] for k in ("to", "hid", "at", "started", "users", "invites", "left_out")
                                 if k in w} | {"pending": True, "asked": int(w.get("abandoned") or 0)})
            res = fed_step_down(sb.load_config(), to, taken, "fed-sync")
            changed = list(handover_state().get("changed_since") or [])
            fed_log(st, f"{to} took the main role after all (the hand-over given up here with --abandon had reached "
                        f"it): this machine is a secondary now. Account changes made here since are not on {to}; "
                        "redo them there" + (": " + ", ".join(changed)[:300] if changed else ""))
            for n in res.get("notes") or []:
                fed_log(st, n)
            sb.log_event("main_handover_abandoned_but_taken", "fed-sync", to=to, stepped_down=True, names=changed[:50])
        if keep != watch:
            sb.write_json(HANDOVER_ABANDONED, keep, mode=0o600)
        return sbfed.role(sb.load_config())


def machines_overview(cfg):
    """`box machines`: every machine in BOXES, which one is the main one, and what disagrees."""
    cfg = sb.load_config()
    boxes, me, now = sb.boxes(cfg), fed_me(cfg), time.time()
    st, hs = fed_state(), handover_state()
    docs = {p: d for p, d in st["docs"].items() if p in boxes and p != me}
    my_role = sbfed.role(cfg)
    mains = sbfed.primaries(docs, now)
    rows = []
    for n in boxes:
        d = docs.get(n) or {}
        if n == me:
            role, age = my_role, 0
        else:
            role = d.get("role") if sbfed.fresh(d, now) else ""
            age = int((now - int(d.get("ts") or 0)) // 60) if d else None
        main = (n == me and my_role == "primary") or n in mains
        rows.append({"name": n, "here": n == me, "role": role or "unknown", "main": main, "age_min": age,
                     "problem": st["applied"].get("err:" + n) or ""})
    every = sorted(set(mains) | ({me} if my_role == "primary" else set()))
    warn = ""
    if len(every) > 1:
        warn = (f"{' and '.join(every)} all say they are the main machine. The other machines go on following the one they know "
                "until one hands over (box machines main NAME on it) or is set back to a secondary.")
    pending = ""
    if hs.get("pending"):
        pending = f"A hand-over to {hs.get('to')} isn't confirmed yet; this machine checks at every sync."
    for w in handover_abandoned():
        pending += (" " if pending else "") + (f"The hand-over to {w.get('to')} was given up here, but "
                                                f"{w.get('to')} hasn't answered about it yet; this machine asks at "
                                                "every sync and starts no new hand-over until then.")
    notes = ""
    if hs.get("to") and hs.get("done") and hs.get("notes"):
        notes = f"After the hand-over to {hs['to']}: " + "; ".join(map(str, hs["notes"]))
    return {"ok": True, "machines": rows, "here": me, "warning": warn, "pending": pending, "notes": notes,
            "waiting": hs.get("to") if hs.get("pending") else "",
            "watched": sorted({str(w.get("to")) for w in handover_abandoned()}),
            "joining": [j for j in (sb.read_json(os.path.join(sb.STATE_DIR, "fed", "joins-view.json"), {}) or {}).get("joining") or []
                        if j.get("waiting") or j.get("missing")],
            "last": {k: hs.get(k) for k in ("to", "from", "at") if hs.get(k)}}


def cmd_fed_handover(cfg, a):
    res = fed_handover(cfg, a.to, "root", force=a.force)
    if not res.get("ok"):
        die(res.get("error") or "failed")
    print(res["message"])
    for n in res.get("notes") or []:
        print("note: " + n)


def handover_run():
    r = sb.read_json(HANDOVER_RUN, {}) or {}
    return r if isinstance(r, dict) else {}


def machines_main_start(cfg, by, to, force):
    """`box machines main NAME` (admin drop): start the hand-over as its own job, so the admin daemon stays free
    for everyone else meanwhile (it can take minutes); box follows it with machines_main_status."""
    cfg = sb.load_config()
    to = str(to or "").strip().lower()[:64]
    why = handover_not_ready(cfg, fed_me(cfg), to)
    if why:
        return {"ok": False, "error": why}
    cur, now = handover_run(), time.time()
    if cur.get("state") == "running" and (job_alive(cur.get("unit")) or now - float(cur.get("started") or 0)
                                          < JOB_GRACE_S):
        return {"ok": False, "error": f"A hand-over to {cur.get('to')} is running already. box machines shows it."}
    rid, unit = secrets.token_hex(8), f"sharedbox-handover-{int(now)}"
    sb.write_json(HANDOVER_RUN, {"id": rid, "to": to, "by": by, "force": bool(force), "state": "running",
                                 "started": int(now), "unit": unit}, mode=0o600)
    if not start_job(unit, f"treehouse: handing the main role to {to}", "fed-handover-job"):
        sb.write_json(HANDOVER_RUN, dict(handover_run(), state="finished", result={
            "ok": False, "error": "The hand-over couldn't start. Nothing changed."}), mode=0o600)
        return {"ok": False, "error": "The hand-over couldn't start. Nothing changed."}
    return {"ok": True, "running": True, "run": rid}


def machines_main_status(cfg, rid):
    cur = handover_run()
    if not rid or cur.get("id") != rid:
        return {"ok": False, "error": "That hand-over isn't known here any more. box machines shows where things stand."}
    if cur.get("state") == "finished":
        return dict(cur.get("result") or {"ok": False, "error": "no result"}, finished=True)
    if not job_alive(cur.get("unit")) and time.time() - float(cur.get("started") or 0) > JOB_GRACE_S:
        return {"ok": False, "error": RUN_STOPPED}
    return {"ok": True, "running": True}


def cmd_fed_handover_job(cfg, a):
    """The hand-over job machines_main_start started: reads what to do from fed/handover-run.json, never argv."""
    cur = handover_run()
    if cur.get("state") != "running":
        return
    res = fed_handover(cfg, cur.get("to"), cur.get("by") or "owner", force=bool(cur.get("force")))
    now_run = handover_run()
    if now_run.get("id") == cur.get("id"):
        sb.write_json(HANDOVER_RUN, dict(now_run, state="finished", ended=int(time.time()), result=res), mode=0o600)


def machines_action(cfg, by, req):
    op = str(req.get("op") or "list")
    if op == "list":
        return machines_overview(cfg)
    if op == "main":
        return machines_main_start(cfg, by, req.get("box"), bool(req.get("force")))
    if op == "main-status":
        return machines_main_status(cfg, str(req.get("run") or "")[:32])
    if op == "abandon":
        return machines_abandon(cfg, by, bool(req.get("force")), str(req.get("box") or "")[:64])
    return {"ok": False, "error": "unknown request"}
