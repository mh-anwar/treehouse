"""Federation: the same friend accounts on every treehouse box (docs/multibox.md, "Accounts across boxes").

The primary box (BOX_ROLE=primary, where invites happen and the public site lives) is the only source of truth
for which accounts exist. Every machine publishes a small *roster* (users, uids, status, limits, the per-user
box-to-box SSH key and this machine's SSH host key), signed by that machine's root-only ed25519 key
(`ssh-keygen -Y sign`, namespace treehouse-roster). sharedbox-web serves it to the machines in BOXES at
GET /api/peer/roster; each machine's root (`sharedbox-admin fed-sync`, a 5-minute timer, no daemon) pulls the
others', verifies the signature against /etc/sharedbox/fed/allowed_signers, and:
  - on a secondary: creates missing accounts with the SAME uid/gid (so the same port block, file owners and
    limits), resumes/suspends them to match, never deletes a home (removed upstream = suspended here);
  - on every machine: authorizes the user's keys from the other machines in a managed block of their
    ~/.ssh/authorized_keys, writes `Host <box>` blocks and pinned host keys, so `ssh oakbox` and
    `box run --anywhere` work as that user with no prompt, in both directions;
  - then, as the user, links their T3 Code on each machine to the other one (`t3 environment link`), copies the
    GitHub token (long-lived, safe to share) and git identity from the home box, and the Claude one-year token
    (`claude setup-token`, ~/.config/treehouse/claude-token, read by the claude shim; the newest copy wins).
    Codex logins and T3 Connect are NOT copied (Codex refresh tokens rotate and OpenAI says not to share
    auth.json; a T3 Connect authorization belongs to one machine): the dashboard's "Your machines" row starts
    them on every other machine at once (`box _portal peer-login KEY`) and shows one approve link per box.

Trust: an attacker who can bind the web port on a peer (a friend, if sharedbox-web is down) can serve any JSON,
but can't sign it; a replayed old roster is refused by its serial. Root on any listed box is the owner.

This module is pure logic plus tiny I/O helpers that take their paths explicitly, so it's unit-testable.
Stdlib only.
"""

import base64
import calendar
import glob
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

NAMESPACE = "treehouse-roster"
FED_ETC = "/etc/sharedbox/fed"               # root 0700: box_ed25519 (signing key), allowed_signers
ROSTER_REL = "fed/roster.json"               # under STATE_DIR, 0644: what sharedbox-web serves to peers
STATE_REL = "fed/state.json"                 # under STATE_DIR, root 0600: serials, last good peer rosters
MAX_AGE = 2 * 86400       # a roster older than this changes no accounts (a stale box never suspends anyone)
KEEP_KEYS_DAYS = 14       # a peer silent this long: its keys are dropped from authorized_keys
SKEW = 600
MAX_KEYS = 20
MAX_BYTES = 256 << 10
LINK_EVERY = 12 * 3600    # the as-user link pass (T3 links, gh token) per user, unless something changed
RELINK_DAYS = 7           # T3 links last 30 days: renew when fewer than this are left
BEGIN = "# >>> treehouse boxes (managed by sharedbox; edits inside are replaced) >>>"
END = "# <<< treehouse boxes <<<"
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
NAME_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
STATUSES = ("active", "suspended")
LIMIT_KEYS = ("CPU_WEIGHT", "IO_WEIGHT", "MEMORY_LOW", "MEMORY_HIGH", "MEMORY_MAX", "MEMORY_SWAP_MAX", "TASKS_MAX",
              "DISK_BUDGET_GB")
# Settings meant to be the same on every linked machine (docs/multibox.md, "The same settings everywhere"). What belongs to one machine
# stays out: its role, addresses, sign-ins, memory and folders.
SHARED_SETTINGS = ("AUTO_UPDATE", "BACKUP_AUTO", "BACKUP_EVERY_HOURS", "BACKUP_KEEP", "BACKUP_START_HOUR", "DISK_BUDGET_GB", "JANITOR_MODE",
                   "JOIN_MODE", "NOTIFY", "PROBLEM_AGENT", "PROBLEM_STEWARDS", "REBOOT_TIME", "SCHEDULED_REBOOT_DAYS", "T3_IDLE_STOP_HOURS", "TASKS_MAX", "TUNE_CPU_MITIGATIONS",
                   "UPDATE_REBOOT")
NIX_ONLY = {"TUNE_CPU_MITIGATIONS": "services.treehouse.machine.cpuMitigations"}     # needs a new system version and a restart
SETTING_RE = re.compile(r"[A-Za-z0-9 ._:/@,+%=-]{0,64}")
class _DirectOpener:
    """urllib straight to the tailnet, never a proxy. Built at the first request, not at import: building it loads
    the TLS CA bundle (~12 ms of CPU), which every per-minute timer that only imports this module paid on each run."""
    _opener = None

    def open(self, *args, **kwargs):
        if _DirectOpener._opener is None:
            _DirectOpener._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return _DirectOpener._opener.open(*args, **kwargs)


_OPENER = _DirectOpener()


def role(cfg, state_dir=None, me=None):
    """primary (default; makes accounts) | secondary (copies them from the primary).

    When the Successor rule is armed (`SUCCESSOR_MODE` is active), consults runtime `authority.json`
    so a boot rollback to an older generation (which reads only BOX_ROLE=secondary) always comes up safely as
    secondary while the armed fleet follows the current witness-backed primary.
    """
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    if mode == "active":
        import sbcommon as sb
        import sbsuccessor
        sd = state_dir if state_dir is not None else sb.STATE_DIR
        who = me or self_name(sb.boxes(cfg), "", os.uname().nodename)
        return sbsuccessor.effective_role(cfg, sd, who)
    return "secondary" if str(cfg.get("BOX_ROLE") or "").strip().lower() == "secondary" else "primary"


def self_name(boxes, my_ip, hostname):
    return next((n for n, ip in boxes.items() if ip == my_ip), (hostname or "").split(".")[0].lower())


# ---------- keys ----------

def clean_key(line):
    """A plain public key line (type, base64, optional tidy comment) or None. No options, ever: a roster can't
    smuggle command=/from= into authorized_keys."""
    parts = str(line or "").strip().split()
    if len(parts) < 2 or parts[0] not in KEY_TYPES or len(parts[1]) > 2000:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    n = int.from_bytes(blob[:4], "big") if len(blob) > 4 else 0
    if blob[4:4 + n].decode("ascii", "replace") != parts[0]:
        return None
    comment = re.sub(r"[^A-Za-z0-9@._+-]", "", " ".join(parts[2:]))[:64]
    return f"{parts[0]} {parts[1]}" + (f" {comment}" if comment else "")


def key_id(line):
    p = line.split()
    return f"{p[0]} {p[1]}" if len(p) >= 2 else line


PRINT_RE = re.compile(r"[0-9a-f]{64}")


def key_print(line):
    """SHA-256 of a plain public key, whatever its comment; "" for anything else, a line with options too."""
    k = clean_key(line)
    return hashlib.sha256(key_id(k).encode()).hexdigest() if k else ""


def account_key_prints(home):
    """Fingerprints of an account's own SSH keys (~/.ssh/id_*.pub), for its machine's roster."""
    out = set()
    for p in sorted(glob.glob(os.path.join(glob.escape(home), ".ssh", "id_*.pub")))[:MAX_KEYS]:
        try:
            if os.path.isfile(p):   # never wait on a pipe
                with open(p, errors="replace") as f:
                    out.add(key_print(f.read(16 << 10)))
        except OSError:
            continue
    return sorted(out - {""})


def managed_block(text, lines):
    """text with our BEGIN..END block replaced by `lines` (appended when missing, removed when lines is empty).
    Everything outside the block is the user's and is kept byte for byte."""
    text = text or ""
    pat = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S)
    body = (BEGIN + "\n" + "".join(l + "\n" for l in lines) + END + "\n") if lines else ""
    if pat.search(text):
        return pat.sub(lambda _m: body, text, count=1)
    if not body:
        return text
    return text + ("" if not text or text.endswith("\n") else "\n") + body


def outside_block(text):
    """The user's own lines (outside our block)."""
    return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", "", text or "", flags=re.S)


def own_keys(authorized_text):
    """Valid keys the user put in ~/.ssh/authorized_keys themselves (their laptop): sent from their home box so
    their laptop reaches the other machines too."""
    out = []
    for line in outside_block(authorized_text).splitlines():
        k = clean_key(line)
        if k and key_id(k) not in {key_id(x) for x in out}:
            out.append(k)
    return out[:MAX_KEYS]


# ---------- roster ----------

def build_roster(box, box_role, users, serial, now, host_key="", power=None, holds=None,
                 handover=None, public=False, record=None, record_sha="", recovery=None, maintenance=None,
                 maintenance_for=None, nix=None, settings=None, witness=None, owner_keys=None, machines=None):
    """users: {name: {uid, status, home, limits, keys}}. Keys are cleaned here; bad entries dropped.
    power: this machine's wired ports and LANs (sbpower.self_report), so the others can turn it on after it's off;
    holds: {box: {at, by}} machines turned off on purpose, so a machine that was off at the time learns it too.
    handover: the last move of the main role this machine took part in ({"to"|"from": box, "at", "id"}), so the
    other machines know which of two main machines is the current one (primaries) and re-home their copies.
    public: this machine runs the public site's tunnel connector, so no other machine starts one too.
    record: the friend-level copy of this machine's record (sbrecord.public_copy: rosters are readable by every
    account on every machine, so never the full one); left out when the roster would get too big.
    record_sha: the full record's digest: root on the other machines fetches the full record with a signed request
    (sbpower op "record") when it changes.
    recovery: this machine's recovery SSH key, host key, port and LAN/link-local addresses and MACs
    (sharedbox-recovery; checked by sbrecovery.clean_info), so the others can reach it when Tailscale is down.
    maintenance: this machine's planned-maintenance mark ({at, until, why, cleared}; sbrecovery.clean_mark), so the
    others don't alert about it, wake it or wait for it, even the ones that were off when it was set.
    maintenance_for: {machine: mark} marks set here for other machines that can't announce one themselves.
    nix: this machine's public key and build features for Nix builds across machines (sbnixremote.offer).
    witness: on the main machine, the outside witness the others use too (sbwitness.clean_offer).
    settings: on the main machine, the shared settings the others compare theirs with (shared_settings).
    owner_keys: fingerprints of the owner account's SSH keys here (account_key_prints), so the security check on the others
    knows them. They authorize nothing, and no key or comment is in them: every account can read a roster.
    machines: what lib/sbjoin.py needs: the main machine's `list` of machines, or whom this one takes it from (`list_from`); `links`
    (whose key it trusts, and when it last read their roster); `differs`; `backup_on`; `owner_ssh`; `owner_name`, what the owner account is called here (its sign-ins go to that account only). The readers check each."""
    out = {}
    for name, u in sorted(users.items()):
        if not NAME_RE.fullmatch(name) or not isinstance(u.get("uid"), int):
            continue
        keys = [k for k in (clean_key(x) for x in u.get("keys") or []) if k][:MAX_KEYS]
        lim = {k: str(v) for k, v in (u.get("limits") or {}).items() if k in LIMIT_KEYS and v not in (None, "")}
        out[name] = {"uid": u["uid"], "status": u.get("status") if u.get("status") in STATUSES else "suspended",
                     "home": u.get("home") or box, "limits": lim, "keys": keys}
    doc = {"v": 1, "box": box, "role": box_role, "serial": int(serial), "ts": int(now),
           "host_key": clean_key(host_key) or "", "users": out}
    if power is not None:
        import sbpower
        doc["power"] = sbpower.clean_report(power)
    if holds:
        doc["holds"] = {n: {"at": int(h.get("at") or 0), "by": str(h.get("by") or "")[:64],
                            **({"cleared": int(h["cleared"])} if isinstance(h.get("cleared"), (int, float)) else {})}
                        for n, h in list(holds.items())[:32] if isinstance(h, dict) and NAME_RE.fullmatch(str(n))}
    h = clean_handover(handover)
    if h:
        doc["handover"] = h
    if recovery:
        import sbrecovery
        info = sbrecovery.clean_info(recovery)
        if info:
            doc["recovery"] = info
    if maintenance:
        import sbrecovery
        mark = sbrecovery.clean_mark(maintenance, now)
        if mark:
            doc["maintenance"] = mark
    if isinstance(maintenance_for, dict):
        import sbrecovery
        marks = {n: sbrecovery.clean_mark(m, now) for n, m in list(maintenance_for.items())[:32]
                 if NAME_RE.fullmatch(str(n)) and n != box}
        marks = {n: m for n, m in marks.items() if m and not sbrecovery.mark_expired(m, now)}  # run out: dropped
        if any(marks.values()):
            doc["maintenance_for"] = {n: m for n, m in marks.items() if m}
    if nix:
        doc["nix"] = nix
    if witness and box_role == "primary":
        import sbwitness
        offer = sbwitness.clean_offer(witness)
        if offer:
            doc["witness"] = offer
    if settings and box_role == "primary":
        doc["settings"] = clean_settings(settings)
    prints = [k for k in owner_keys or [] if isinstance(k, str) and PRINT_RE.fullmatch(k)][:MAX_KEYS]
    if prints:
        doc["owner_keys"] = prints
    for k in ("list", "list_from", "links", "differs", "backup_on", "owner_ssh", "owner_name", "t3_copy", "successor_keys"):
        if (machines or {}).get(k) is not None:
            doc[k] = machines[k]
    if public:  # the tunnel id it runs (True when it doesn't know it)
        doc["public"] = public if isinstance(public, str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", public) else True
    if isinstance(record_sha, str) and re.fullmatch(r"[0-9a-f]{64}", record_sha):
        doc["record_sha"] = record_sha
    if isinstance(record, dict) and len(encode(doc)) + len(encode(record)) < MAX_BYTES - (16 << 10):
        doc["record"] = record
    return doc


def encode(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


OWNER_NAME_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
ROSTER_DICTS = ("handover", "holds", "links", "list", "list_from", "maintenance", "maintenance_for", "nix", "owner_ssh", "power", "record",
                "recovery", "settings", "witness")


def check_roster(doc, peer, last_serial, now):
    """(ok, why). ok=False: ignore it entirely (keep the last good one)."""
    if not isinstance(doc, dict) or doc.get("v") != 1:
        return False, "not a roster"
    if doc.get("box") != peer:
        return False, f"signed for {doc.get('box')!r}, expected {peer!r}"
    if doc.get("role") not in ("primary", "secondary"):
        return False, "bad role"
    if not isinstance(doc.get("serial"), int) or not isinstance(doc.get("ts"), int):
        return False, "no serial"
    if doc["serial"] < (last_serial or 0):
        return False, "older than one already seen (replay?)"
    if doc["ts"] > now + SKEW:
        return False, "from the future (clock?)"
    if doc["serial"] > (now + SKEW) * 1000:      # milliseconds: a huge one would lock out every later roster of that name
        return False, "a serial from the future"
    if not isinstance(doc.get("users"), dict):
        return False, "no users"
    ok = all(isinstance(u, dict) and isinstance(u.get("keys") or [], list) and isinstance(u.get("limits") or {}, dict) for u in doc["users"].values()) \
        and all(isinstance(doc[k], (dict, type(None))) for k in ROSTER_DICTS if k in doc)
    try:
        json.dumps(doc, ensure_ascii=False).encode()       # text no file or log here could hold
    except (ValueError, RecursionError):
        ok = False
    return (True, "") if ok else (False, "malformed")     # one machine's odd roster must not stop the others' syncs


def fresh(doc, now):
    return isinstance(doc, dict) and now - int(doc.get("ts") or 0) <= MAX_AGE


def clean_settings(d):
    """Only the shared keys, with values sharedbox.conf can hold."""
    return {k: str(d[k]) for k in SHARED_SETTINGS if isinstance(d, dict) and isinstance(d.get(k), (str, int))
            and SETTING_RE.fullmatch(str(d[k]))}


def shared_settings(cfg, cmdline=None):
    """This machine's values of the shared settings, defaults included: an older sharedbox.conf leaves out what a newer
    template sets. The CPU protections are read from the running system: on NixOS the conf line decides nothing."""
    if cmdline is None:
        try:
            with open("/proc/cmdline") as f:
                cmdline = f.read()
        except OSError:
            cmdline = ""
    out = {k: str(cfg[k]) for k in SHARED_SETTINGS if cfg.get(k) is not None}
    out["TUNE_CPU_MITIGATIONS"] = "off" if "mitigations=off" in cmdline.split() else "auto"
    return clean_settings(out)


def settings_drift(mine, theirs, own=""):
    """{key: [here, on the main machine]} for shared settings that differ. own: SETTINGS_OWN, the keys this machine keeps for itself.
    An empty value and "off" are the same choice for a switch."""
    keep = set(re.split(r"[\s,]+", str(own or "")))
    same = {"": "off", "0": "off", "no": "off", "false": "off", "1": "on", "yes": "on", "true": "on"}

    def norm(k, v):
        return same.get(v.lower(), v) if k in ("AUTO_UPDATE", "BACKUP_AUTO", "PROBLEM_AGENT") else v
    return {k: [mine.get(k, ""), v] for k, v in clean_settings(theirs).items()
            if k not in keep and norm(k, mine.get(k, "")) != norm(k, v)}


def plan_accounts(upstream, local, passwd, uid_lo, uid_hi, peers=None):
    """What a secondary does to match the primary's roster `upstream`. Never deletes.

    local:  this machine's registry records {name: {uid, status, home_box}} (only friends' accounts)
    passwd: {name: uid} of every account on this machine (plus groups' gids under the key "gid:<n>" -> name)
    peers:  the other machines' last good rosters: a copy whose home machine handed the main role to `upstream`'s
            machine (handed_over) moves to the new main machine ("rehome", detail = the old home) instead of
            being reported as a conflict.
    Returns [(action, name, detail)], action in create|rehome|resume|suspend|limits|conflict."""
    box = upstream["box"]
    users = upstream.get("users") or {}
    uid_owner = {uid: n for n, uid in passwd.items() if not n.startswith("gid:")}
    gid_owner = {int(n[4:]): uid for n, uid in passwd.items() if n.startswith("gid:")}
    out = []
    for name, u in sorted(users.items()):
        uid = u.get("uid")
        if not NAME_RE.fullmatch(name) or not isinstance(uid, int) or not uid_lo <= uid <= uid_hi:
            out.append(("conflict", name, "uid outside the friends' range"))
            continue
        if u.get("home") not in (None, box):
            continue  # someone else's home: only the home box decides about it
        rec = local.get(name)
        active = u.get("status") == "active"
        if rec is None:
            if name in passwd:
                out.append(("conflict", name, "an account with that name already exists here (not a treehouse one)"))
            elif uid in uid_owner:
                out.append(("conflict", name, f"uid {uid} is taken here by {uid_owner[uid]}"))
            elif uid in gid_owner:
                out.append(("conflict", name, f"gid {uid} is taken here by group {gid_owner[uid]}"))
            elif active:
                out.append(("create", name, uid))
            continue
        if rec.get("home_box") != box:
            old = rec.get("home_box")
            if not old or not handed_over(old, upstream, (peers or {}).get(old), peers=peers):
                out.append(("conflict", name, "a local account here, not a copy from " + box))
                continue
            out.append(("rehome", name, old))
            rec = dict(rec, home_box=box)
        if rec.get("uid") != uid:
            out.append(("conflict", name, f"uid differs (here {rec.get('uid')}, {box} {uid})"))
            continue
        if active and rec.get("status") != "active":
            out.append(("resume", name, ""))
        elif not active and rec.get("status") == "active":
            out.append(("suspend", name, f"suspended on {box}"))
        if (rec.get("limits") or {}) != (u.get("limits") or {}):
            out.append(("limits", name, u.get("limits") or {}))
    for name, rec in sorted(local.items()):
        if rec.get("home_box") == box and name not in users and rec.get("status") == "active":
            out.append(("suspend", name, f"removed on {box} (home kept here)"))
    return out


# ---------- moving the main role (sharedbox-admin fed-handover; `box machines main NAME`) ----------
# The main machine (primary) signs a package with everything that only it keeps (full account records with the
# emails the public front door matches, group servers, the skills catalog, open invites) and asks the new one to
# take it. Both then say so in their rosters ("handover"), which is how every other machine learns it.

HANDOVER_REL = "fed/handover.json"        # under STATE_DIR, root:<web user> 0640, only while a hand-over runs
HANDOVER_STATE_REL = "fed/handover-state.json"   # under STATE_DIR, root 0600: this machine's last hand-over
HANDOVER_MAX_BYTES = 16 << 20
HANDOVER_TTL = 600        # a package older than this is refused
HANDOVER_PENDING_S = 3600 # an unconfirmed hand-over: after this, the old main machine asks the new one directly
OFFLINE_S = 900           # a machine whose newest roster is older than this is taken to be off (3 missed syncs)
PUBLIC_FRESH_S = 900      # a roster's "public" (it runs the public site) counts only this long
ID_RE = re.compile(r"[0-9a-f]{32}")
SHARED_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def public_id(hid):
    """What rosters show of a hand-over id. The id itself is the key to the package while the hand-over runs (only
    root on the two machines knows it); rosters are readable by every account, so they carry a hash of it."""
    import hashlib
    return hashlib.sha256(("treehouse-handover:" + str(hid)).encode()).hexdigest()[:32]


def clean_handover(h):
    """The roster's "handover" field: {"to"|"from": box, "at": ts, "id": public_id}, or None. A main machine that is
    still waiting for the new one's answer says {"to": box, "pending": true, ...}."""
    if not isinstance(h, dict) or not ID_RE.fullmatch(str(h.get("id") or "")):
        return None
    side = "to" if "to" in h else "from"
    if not NAME_RE.fullmatch(str(h.get(side) or "")) or not isinstance(h.get("at"), (int, float)):
        return None
    out = {side: h[side], "at": int(h["at"]), "id": h["id"]}
    if side == "to" and h.get("pending") is True:
        out["pending"] = True
    return out


def handed_over(old, new_doc, old_doc=None, peers=None):
    """Did machine `old` hand the main role to the machine whose roster is new_doc (directly, or along a signed chain
    A -> B -> C through `peers`)? Every hop requires the previous holder's own signed roster saying role=secondary
    and a non-pending "to": next (and matching hand-over id on the final hop when both carry one). The new main
    machine's "from" alone is never enough: any linked machine could claim it."""
    if not isinstance(new_doc, dict) or new_doc.get("role") != "primary":
        return False
    target = new_doc.get("box")
    if not target or not old or old == target:
        return False
    nh = new_doc.get("handover") or {}
    docs = dict(peers or {})
    if old_doc is not None:
        docs[old] = old_doc
    cur, seen = old, {old}
    while True:
        cdoc = docs.get(cur)
        if not isinstance(cdoc, dict) or cdoc.get("role") != "secondary":
            return False
        oh = cdoc.get("handover") or {}
        nxt = oh.get("to")
        if not nxt or oh.get("pending"):
            return False
        if nxt == target:
            return not (nh.get("from") == cur and nh.get("id") and oh.get("id") and nh["id"] != oh["id"])
        if nxt in seen or not peers:
            return False
        seen.add(nxt)
        cur = nxt


def public_sites(docs, now, me="", tunnel="", superseded_before=None):
    """The other machines whose recent roster (PUBLIC_FRESH_S) says they run the public site's tunnel connector
    for this tunnel (rosters name it; a bare true from an older version counts for any tunnel).
    superseded_before: {peer: ts} of peers whose main role was superseded at ts; their pre-takeover roster is ignored
    once it is at least 600 s old (past the takeover fence window) so a dead main doesn't block the site for 15 min."""
    sup = superseded_before or {}
    out = []
    for p, d in docs.items():
        pub = d.get("public") if isinstance(d, dict) and p != me else None
        if not pub:
            continue
        ts = int(d.get("ts") or 0)
        if now - ts > PUBLIC_FRESH_S:
            continue
        if p in sup and ts <= int(sup[p] or 0) and now - ts >= 600:
            continue
        if pub is True or not tunnel or pub == tunnel:
            out.append(p)
    return sorted(out)


def superseded(p, d, claims, now):
    """Is main machine p's claim (its roster d) taken over by another main machine q's roster? Believed only while p
    is silent since: q says it took over from p at a time no later than now (plus clock skew), p's newest roster is
    no newer than that (both times are p's clock: q records the package's time), and p hasn't been heard from for
    OFFLINE_S. While p keeps publishing as the main machine, both count (nobody is followed), except when p's own
    roster says it is handing the role to q (pending, with the same id q says it took): then q's claim wins, as p
    steps down as soon as it hears from q."""
    ph = d.get("handover") or {}
    if ph.get("pending") and ph.get("to") in claims and ph.get("to") != p:
        qh = claims[ph["to"]].get("handover") or {}
        if qh.get("from") == p and qh.get("id") == ph.get("id"):
            return True
    if now - int(d.get("ts") or 0) <= OFFLINE_S:
        return False
    for q, o in claims.items():
        if q == p:
            continue
        h = o.get("handover") or {}
        at = h.get("at")
        if h.get("from") == p and isinstance(at, int) and at <= now + SKEW and int(d.get("ts") or 0) <= at:
            return True
    return False


def primaries(docs, now):
    """The machines (peer names) that are the main one per their fresh rosters, minus claims another main machine
    took over while that machine was off (superseded), so a main machine turned off right after handing over
    doesn't leave two. More than one name: the machines disagree, and nobody follows either (fed_sync)."""
    claims = {p: d for p, d in docs.items() if isinstance(d, dict) and d.get("role") == "primary" and fresh(d, now)}
    return sorted(p for p, d in claims.items() if not superseded(p, d, claims, now))


def build_handover(frm, to, users, shared, skills, invites, now, hid):
    """The signed package's document. users: the registry's records (as users.json has them, emails included);
    shared: shared.json; skills: {name: {"by", "files": {relpath: {text, exec}}}} (what `box skills share` sends
    root, so the new machine checks them the same way); invites: {sha256: record} (open ones)."""
    return {"v": 1, "kind": "handover", "from": frm, "to": to, "ts": int(now), "id": hid,
            "users": {n: r for n, r in (users or {}).items() if NAME_RE.fullmatch(n) and isinstance(r, dict)},
            "shared": {n: r for n, r in (shared or {}).items() if SHARED_RE.fullmatch(n) and isinstance(r, dict)},
            "skills": skills or {}, "invites": invites or {}}


def check_handover(doc, frm, me, now, hid):
    """(ok, why) for a package this machine fetched from `frm` after `frm` asked it to take hand-over `hid`."""
    if not isinstance(doc, dict) or doc.get("v") != 1 or doc.get("kind") != "handover":
        return False, "not a hand-over package"
    if doc.get("from") != frm or doc.get("to") != me:
        return False, f"made for {doc.get('to')!r} by {doc.get('from')!r}"
    if doc.get("id") != hid or not ID_RE.fullmatch(str(hid or "")):
        return False, "a different hand-over than the one asked for"
    ts = doc.get("ts")
    if not isinstance(ts, int) or ts > now + SKEW or now - ts > HANDOVER_TTL:
        return False, "too old or from the future (clock?)"
    for k in ("users", "shared", "skills", "invites"):
        if not isinstance(doc.get(k), dict):
            return False, f"no {k}"
    return True, ""


def merge_handover(users, local, passwd, uid_lo, uid_hi, frm, peers=None, frm_doc=None, skip_bad=False):
    """What this machine's account records become when it takes the main role from `frm`.

    users: frm's records; local: this machine's; passwd: {name: uid} here.
    peers, frm_doc: when supplied, a local copy whose home_box handed over to `frm` along a signed chain is accepted
    instead of rejected.
    skip_bad: when True (emergency/automatic takeover), an odd account is quarantined (skipped and reported in
    problems) rather than failing the whole take-over.
    Returns (records, taken, skipped, problems). records: the complete new registry "users" (this machine's
    records not in the package are kept as they are); taken: the friends whose home is now this machine; skipped:
    friends that stay where they are (suspended ones never copied here, and records frm itself only holds as copies
    from elsewhere); problems: reasons to refuse a planned hand-over (or notes when skip_bad is True)."""
    out = {n: dict(r) for n, r in local.items()}
    taken, skipped, problems = [], [], []
    for name, rec in sorted(users.items()):
        uid = rec.get("uid")
        if rec.get("home_box") not in (None, "", frm):
            skipped.append(name)  # frm's copy of someone homed elsewhere: not frm's to hand over
            continue
        if not NAME_RE.fullmatch(name) or not isinstance(uid, int) or not uid_lo <= uid <= uid_hi:
            problems.append(f"{name}: not a friend account (uid {uid})")
            if skip_bad:
                skipped.append(name)
            continue
        here = passwd.get(name)
        if here is None:
            if rec.get("status", "active") == "active":
                problems.append(f"{name} has no account here yet (the next sync copies it; try again in a few "
                                "minutes)")
                if skip_bad:
                    skipped.append(name)
            else:
                skipped.append(name)
            continue
        if here != uid:
            problems.append(f"{name} has uid {here} here, {uid} there")
            if skip_bad:
                skipped.append(name)
            continue
        if name not in local:
            problems.append(f"{name} is an account here that isn't a copy of the friend's")
            if skip_bad:
                skipped.append(name)
            continue
        old_home = local[name].get("home_box")
        if old_home != frm and not (old_home and frm_doc and handed_over(old_home, frm_doc, (peers or {}).get(old_home),
                                                                         peers=peers)):
            problems.append(f"{name} here is not a copy from {frm}")
            if skip_bad:
                skipped.append(name)
            continue
        new = {k: v for k, v in rec.items() if k != "home_box"}
        new["uid"] = uid
        out[name] = new
        taken.append(name)
    return out, taken, skipped, problems


def merge_keys(local_uids, rosters, now):
    """{name: [keys]} to authorize on this machine: every peer's keys for a user with the SAME uid here. A peer
    silent for KEEP_KEYS_DAYS stops counting."""
    out = {n: [] for n in local_uids}
    for doc in rosters.values():
        if not isinstance(doc, dict) or now - int(doc.get("ts") or 0) > KEEP_KEYS_DAYS * 86400:
            continue
        for name, u in (doc.get("users") or {}).items():
            if name not in local_uids or u.get("uid") != local_uids[name] or u.get("status") != "active":
                continue
            for k in u.get("keys") or []:
                k = clean_key(k)
                if k and key_id(k) not in {key_id(x) for x in out[name]} and len(out[name]) < MAX_KEYS:
                    out[name].append(k)
    return out


def present_on(rosters, name, uid, now):
    """Boxes (peer names) where `name` is an active account with the same uid, per fresh-enough rosters."""
    out = []
    for peer, doc in sorted(rosters.items()):
        u = ((doc or {}).get("users") or {}).get(name)
        if u and u.get("uid") == uid and u.get("status") == "active" and \
                now - int(doc.get("ts") or 0) <= KEEP_KEYS_DAYS * 86400:
            out.append(peer)
    return out


def ssh_config_lines(boxes, me, user, key_path="~/.ssh/id_treehouse", kh="~/.ssh/treehouse_known_hosts"):
    out = []
    for name, ip in boxes.items():
        if name == me:
            continue
        out += [f"Host {name}", f"  HostName {ip}", f"  User {user}", f"  IdentityFile {key_path}",
                "  IdentitiesOnly yes", f"  UserKnownHostsFile {kh} ~/.ssh/known_hosts", ""]
    return out[:-1] if out else out


def known_hosts_lines(boxes, rosters):
    """Pinned host keys from the signed rosters: no trust-on-first-use prompt and no MITM on the first login."""
    out = []
    for name, ip in boxes.items():
        k = clean_key(((rosters.get(name) or {}).get("host_key")) or "")
        if k:
            out.append(f"{name},{ip} {key_id(k)}")
    return out


# ---------- T3 linking ----------

def pair_token(url):
    """The pairing code in a `t3 pair` URL (#token=... or ?token=...)."""
    u = urllib.parse.urlsplit(url or "")
    for part in (u.fragment, u.query):
        tok = (urllib.parse.parse_qs(part).get("token") or [""])[0]
        if tok:
            return tok
    return ""


def link_expiry(envs, url):
    """When `t3 environment list --json`'s link to `url` expires (epoch), or 0: no link, or no date we can read."""
    origin = url.rstrip("/")
    for e in envs or []:
        if not isinstance(e, dict) or origin not in [str(x).rstrip("/") for x in e.get("urls") or []]:
            continue
        try:
            # UTC: mktime() - timezone was an hour off whenever local time is in daylight saving
            return calendar.timegm(time.strptime(str(e.get("expiresAt"))[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            return 0
    return 0


def link_due(envs, url, now, days=RELINK_DAYS):
    """True unless `t3 environment list --json` already has a link to `url` that's good for > `days` days. One the other
    side refused, or whose credential is gone, isn't good whatever its date says (T3 still lists it as reachable)."""
    origin = url.rstrip("/")
    for e in envs or []:
        if isinstance(e, dict) and origin in [str(x).rstrip("/") for x in e.get("urls") or []] \
                and "link it again" in str(e.get("lastError")).lower():
            return True
    return link_expiry(envs, url) - now < days * 86400


# Every T3 call of a link pass (listing links here, a pairing code there, linking) starts a sleeping T3, on both
# machines. So each account remembers per other machine when its link expires and how linking went
# (~/.sharedbox/t3-links.json), and a pass:
#   - leaves T3 alone while it sleeps and the remembered link is good for more than RELINK_DAYS;
#   - after a failed link, waits LINK_RETRY_S before the next try (a day, a day, then a week), unless the other
#     machine's T3 now answers with another identity (the likely fix, see below) or the pass is forced.
# A machine cloned from another starts with the same T3 identity (~/.t3/userdata/environment-id) in every account;
# T3 then refuses to link it ("That address is this environment" between the two, "answers as <other>, which is
# already linked at another address" on a third). Both sides see it in the pass; the one whose name sorts later
# gives its T3 a new identity while that T3 is stopped (renews_t3_id).
LINK_RETRY_S = (86400, 86400, 7 * 86400)
T3_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def link_skip(mem, url, now, asleep, peer_id, force=False, days=RELINK_DAYS):
    """Why this pass leaves one machine's T3 link alone ("" = ask T3). mem: what t3-links.json remembers about that
    machine ({url, expires, fails, next_try, peer_id}); peer_id: its T3 identity now ("" if it didn't say)."""
    mem = mem if isinstance(mem, dict) else {}
    if mem.get("url") != url:
        return ""  # never linked at this address: nothing known yet
    if (mem.get("fails") and not force and now < float(mem.get("next_try") or 0)
            and not (peer_id and mem.get("peer_id") and peer_id != mem["peer_id"])):
        return "retry later"
    if asleep and not mem.get("fails") and float(mem.get("expires") or 0) - now > days * 86400:
        return "linked"
    return ""


def link_ok(url, expires, peer_id):
    return {"url": url, "expires": int(expires or 0), "fails": 0, "peer_id": peer_id or ""}


def link_failed(mem, url, now, why, peer_id, here=None, there=None):
    """The record after a failed try: `since` the first failure in this row, `at` this try, and what each side's
    T3 looked like (here/there: {state, version, id}), which sblinkfix hands to the fixing agent."""
    mem = mem if isinstance(mem, dict) and mem.get("url") == url else {}
    fails = int(mem.get("fails") or 0) + 1
    wait = LINK_RETRY_S[min(fails, len(LINK_RETRY_S)) - 1]
    since = int(mem.get("since") or 0) if mem.get("fails") else 0
    return {"url": url, "expires": int(mem.get("expires") or 0), "fails": fails, "next_try": int(now + wait),
            "since": since or int(now), "at": int(now), "peer_id": peer_id or "", "why": str(why)[:200],
            "here": dict(here or {}), "there": dict(there or {})}


def renews_t3_id(me, peer):
    """Two machines whose T3s share one identity: the one whose name sorts later renews its own (both agree)."""
    return str(me) > str(peer)


def link_argv(url, token, access="full-access"):
    return ["t3", "environment", "link", url, "--pairing-code", token, "--access", access]


# ---------- signing (ssh-keygen -Y) ----------

def sign(data, key_path, namespace=NAMESPACE):
    r = subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", key_path, "-n", namespace], input=data,
                       capture_output=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError("ssh-keygen sign failed: " + r.stderr.decode(errors="replace")[-200:])
    return r.stdout.decode()


def verify(data, sig, signers_path, identity, namespace=NAMESPACE):
    with tempfile.NamedTemporaryFile("w", suffix=".sig") as f:
        f.write(sig)
        f.flush()
        r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", signers_path, "-I", identity, "-n", namespace,
                            "-s", f.name], input=data, capture_output=True, timeout=30)
    return r.returncode == 0


def wire(doc, key_path, namespace=NAMESPACE):
    data = encode(doc)
    return {"doc": data.decode(), "sig": sign(data, key_path, namespace)}


def unwire(w, signers_path, identity, namespace=NAMESPACE, max_bytes=MAX_BYTES):
    """(doc, why) from a peer's /api/peer/roster answer (or a signed power request: namespace treehouse-power;
    a hand-over package: max_bytes=HANDOVER_MAX_BYTES)."""
    if not isinstance(w, dict) or not isinstance(w.get("doc"), str) or not isinstance(w.get("sig"), str):
        return None, "not a signed roster"
    try:
        data = w["doc"].encode()
        w["sig"].encode()
    except UnicodeEncodeError:
        return None, "not a signed roster"
    if len(data) > max_bytes:
        return None, "too big"
    if not verify(data, w["sig"], signers_path, identity, namespace):
        return None, "bad signature (or this machine doesn't trust that machine's key yet: sharedbox-admin fed-trust)"
    try:
        return json.loads(data), ""
    except (ValueError, RecursionError):
        return None, "bad JSON"


# A trusted machine's key signs its roster, power requests (lib/sbpower.py), and successor witness messages
# (lib/sbsuccessor.py). Older allowed_signers lines name fewer namespaces: upgrade_signers adds the rest.
SIGNER_NAMESPACES = NAMESPACE + ",treehouse-power,treehouse-successor"


def signer_line(name, pubkey):
    k = clean_key(pubkey)
    if not k or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name or ""):
        return None
    return f'{name} namespaces="{SIGNER_NAMESPACES}" {key_id(k)}'


def upgrade_signers(text):
    """allowed_signers with every line we wrote also trusted for power and successor requests.
    Lines in any other shape are kept as they are."""
    olds = (f'namespaces="{NAMESPACE}" ', f'namespaces="{NAMESPACE},treehouse-power" ')
    out = []
    for ln in (text or "").splitlines(keepends=True):
        for old in olds:
            if f" {old}" in ln:
                ln = ln.replace(old, f'namespaces="{SIGNER_NAMESPACES}" ', 1)
                break
        out.append(ln)
    return "".join(out)


def fetch_key(ip, port, timeout=5):
    """The peer's public roster-signing key (served to boxes in BOXES only), or None."""
    try:
        with _OPENER.open(f"http://{ip}:{port}/api/peer/key", timeout=timeout) as r:
            return clean_key(r.read(4096).decode("ascii", "replace"))
    except Exception:  # noqa: BLE001 - refused, timeout, old version
        return None


def fetch(ip, port, timeout=5):
    try:
        with _OPENER.open(f"http://{ip}:{port}/api/peer/roster", timeout=timeout) as r:
            body = r.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            return None, "too big"
        return json.loads(body), ""
    except urllib.error.HTTPError as ex:
        return None, {403: "doesn't list this machine in BOXES", 404: "needs a treehouse update (or fed-init)"}.get(
            ex.code, f"error {ex.code}")
    except Exception:  # noqa: BLE001 - refused, timeout, bad JSON
        return None, "not reachable"


def fetch_handover(ip, port, hid, timeout=60):
    """The signed hand-over package the main machine at ip offers this machine (GET /api/peer/handover?id=HID,
    served only to the machine it is meant for, with the hand-over's secret id, while the hand-over runs)."""
    try:
        url = f"http://{ip}:{port}/api/peer/handover?" + urllib.parse.urlencode({"id": hid})
        with _OPENER.open(url, timeout=timeout) as r:
            body = r.read(HANDOVER_MAX_BYTES + 1)
        if len(body) > HANDOVER_MAX_BYTES:
            return None, "too big"
        return json.loads(body), ""
    except urllib.error.HTTPError as ex:
        return None, "nothing offered (the hand-over ended?)" if ex.code == 404 else f"error {ex.code}"
    except Exception:  # noqa: BLE001 - refused, timeout, bad JSON
        return None, "not reachable"


def write_private(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
