"""Successor rule for machines: pure protocol core, witness state machine, ranking, and fencing math (docs/successor.md).

Design invariants:
  1. Single authority: only the outside witness grants the main role, by one conditional write on
     {epoch, main, members, counter}. No custom consensus or changing voting quorums.
  2. Timing inequality (all on CLOCK_BOOTTIME, never wall-clock):
       (PERMIT_S + STOP_S) * (1 + CLOCK_ERR) < WAIT_S * (1 - CLOCK_ERR)
       (420 + 90) * 1.005 = 512.55 s < 600 * 0.995 = 597.0 s
  3. Proof of previous reply: every renewal echoes the witness's last reply token, so a one-way-partitioned main
     that can send but cannot hear cannot hold the witness forever.
  4. Role and data are separate ("homes"): with copies off (the default), T3 chats, projects, and agents are
     never stopped, fenced, moved, or held back on any machine, including a returning former main.
  5. Optional peer-confirmation continuation (while the witness is unreachable):
     - Own-promise rule: a machine never acts as main until WAIT_S after it last confirmed another machine (and
       WAIT_S after boot unless resuming its own already-acting epoch). Never confirms an epoch older than the
       highest it durably knows.
     - Every other member in `members` must confirm (not a majority).
     - Membership changes are ordered safely: add -> count new member first, then write witness; remove -> write
       witness first, then stop counting it.
  6. Arming fails safe with old versions: `BOX_ROLE=secondary` in sharedbox.conf everywhere while the real role
     lives in `/var/lib/sharedbox/successor/authority.json`, so rolling back to an older system boots as secondary.

Pure logic, stdlib only. All I/O lives in sharedbox-successor, sbadminsuccessor.py and sbboxsuccessor.py.
"""

import hashlib
import json
import math
import os
import secrets
import time

PERMIT_S = 420.0          # 7 min from *sending* a renewal
STOP_S = 90.0             # 90 s max from permit end to verified stop (then forced restart)
WAIT_S = 600.0            # 10 min silence before any candidate may take over
CLOCK_ERR = 0.005         # 0.5% allowed monotonic clock rate skew
RESTART_NOTICE_MAX_S = 3600.0  # a machine's own restart announcement counts for at most 1 hour
RECORDS_MAX_AGE_S = 86400.0    # small control records must be at most 24 h old to take over
DISK_MIN_FREE_GB = 5.0         # minimum free disk to hold control state and role services
AUTHORITY_REL = os.path.join("successor", "authority.json")
LEASE_RUN = "/run/sharedbox/main-lease"


def timing_safe(permit_s=PERMIT_S, stop_s=STOP_S, wait_s=WAIT_S, clock_err=CLOCK_ERR):
    """Verify the fundamental single-main timing inequality."""
    if permit_s <= 0 or stop_s <= 0 or wait_s <= 0 or not 0 <= clock_err < 0.2:
        return False
    return (permit_s + stop_s) * (1.0 + clock_err) < wait_s * (1.0 - clock_err)


def witness_wait(seconds):
    """Older witnesses have no stored wait. Their minimum is ten minutes."""
    value = float(seconds)
    if not math.isfinite(value):
        raise ValueError("invalid witness wait")
    return max(WAIT_S, value)


def wait_params(wait_min=10):
    """Compute (permit_s, stop_s, wait_s) from SUCCESSOR_WAIT_MIN (minimum 10 min)."""
    wait_s = witness_wait(float(wait_min or 10) * 60)
    stop_s = STOP_S
    # A slower local preference must never extend a permit past the shortest wait a peer can use.
    permit_s = PERMIT_S
    assert timing_safe(permit_s, stop_s, wait_s), "timing inequality violated"
    return permit_s, stop_s, wait_s


def _reply_token(epoch, counter, main, salt=None):
    raw = f"{epoch}:{counter}:{main}:{salt or secrets.token_hex(16)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ---------- Witness state machine (single conditional write) ----------

class WitnessState:
    """In-memory / serialisable state of the single authoritative witness.

    Stores ONLY one small record (no chats, no secrets, no user names). All timestamps are witness monotonic seconds.
    """

    def __init__(self, record=None):
        self.record = dict(record) if isinstance(record, dict) else {}

    @classmethod
    def bootstrap(cls, main, members, boot_id, now, homes=None, wait_s=WAIT_S):
        mems = sorted(set(members) | {main})
        tok = _reply_token(1, 1, main)
        return cls({
            "v": 1,
            "epoch": 1,
            "main": main,
            "members": mems,
            "counter": 1,
            "boot_id": str(boot_id),
            "reply_token": tok,
            "wait_s": witness_wait(wait_s),
            "last_seen": float(now),
            "restart_until": 0.0,
            "forced": False,
            "why": "initial",
            "by": main,
            "homes": dict(homes or {}),
        })

    def snapshot(self):
        return json.loads(json.dumps(self.record))

    def renew(self, sender, epoch, boot_id, ack_token, now):
        """Main renews its permit. Requires proof of previous reply (`ack_token`) unless `boot_id` changed
        (a clean restart of the same main proves the old boot stopped and lets it recover first)."""
        r = self.record
        if not r:
            return False, {}, "witness not initialised"
        if sender != r["main"]:
            return False, self.public_view(), f"{r['main']} is main, not {sender}"
        if int(epoch) != int(r["epoch"]):
            return False, self.public_view(), f"stale epoch {epoch} (current {r['epoch']})"
        same_boot = str(boot_id) == str(r.get("boot_id") or "")
        if same_boot and str(ack_token or "") != str(r.get("reply_token") or ""):
            # The last reply may have been lost. Echoing this new token proves the main machine hears replies again; until
            # then nothing counts as renewed (counter and last_seen stay).
            r["reply_token"] = _reply_token(r["epoch"], r["counter"], r["main"])
            return False, dict(self.public_view(), challenge=r["reply_token"]), "missing proof of previous reply"
        # Advance counter and issue a fresh reply token
        r["counter"] = int(r["counter"]) + 1
        r["boot_id"] = str(boot_id)
        r["reply_token"] = _reply_token(r["epoch"], r["counter"], r["main"])
        r["last_seen"] = float(now)
        r["restart_until"] = 0.0
        return True, {
            "ok": True, "epoch": r["epoch"], "main": r["main"], "members": list(r["members"]),
            "counter": r["counter"], "reply_token": r["reply_token"], "homes": dict(r.get("homes") or {}),
        }, ""

    def announce_restart(self, sender, epoch, duration_s, now):
        """Current main announces a planned restart/update; counts for at most RESTART_NOTICE_MAX_S."""
        r = self.record
        if not r or sender != r["main"] or int(epoch) != int(r["epoch"]):
            return False, "only current main at current epoch may announce restart"
        dur = max(0.0, min(float(duration_s or 0.0), RESTART_NOTICE_MAX_S))
        cap = float(r["last_seen"]) + RESTART_NOTICE_MAX_S
        r["restart_until"] = min(float(now) + dur, cap)
        return True, ""

    def set_members(self, sender, epoch, members, now, wait_s=None):
        """Only the current main updates the member list (add after counting locally; remove before stopping)."""
        r = self.record
        if not r or sender != r["main"] or int(epoch) != int(r["epoch"]):
            return False, "only current main at current epoch may update members"
        mems = sorted({str(m) for m in members if m})
        if r["main"] not in mems:
            return False, "current main must remain in members"
        if wait_s is not None:
            r["wait_s"] = witness_wait(wait_s)
        r["members"] = mems
        return True, ""

    def takeover(self, candidate, expected_epoch, expected_counter, candidate_boot_id, observed_wait_s, now,
                 wait_s=WAIT_S, why="main silent"):
        """Conditional write: grant epoch+1 to `candidate` iff epoch & counter match and silence >= wait_s."""
        r = self.record
        if not r:
            return False, {}, "witness not initialised"
        if candidate not in r.get("members", ()):
            return False, self.public_view(), f"{candidate} is not a member"
        if candidate == r["main"]:
            return False, self.public_view(), f"{candidate} is already main"
        if int(expected_epoch) != int(r["epoch"]) or int(expected_counter) != int(r["counter"]):
            return False, self.public_view(), "state changed (CAS mismatch)"
        wait_s = max(witness_wait(r.get("wait_s", WAIT_S)), witness_wait(wait_s))
        if not math.isfinite(float(observed_wait_s)) or float(observed_wait_s) < wait_s:
            return False, self.public_view(), "candidate wait shorter than required"
        # Respect bounded restart announcement: takeover waits until max(last_seen, restart_until) + wait_s
        base = max(float(r["last_seen"]), float(r.get("restart_until") or 0.0))
        if float(now) - base < float(wait_s):
            return False, self.public_view(), "silence window has not elapsed"
        new_epoch = int(r["epoch"]) + 1
        tok = _reply_token(new_epoch, 1, candidate)
        r.update({
            "epoch": new_epoch,
            "main": candidate,
            "counter": 1,
            "boot_id": str(candidate_boot_id),
            "reply_token": tok,
            "last_seen": float(now),
            "restart_until": 0.0,
            "forced": False,
            "why": str(why)[:160],
            "by": candidate,
        })
        return True, {
            "ok": True, "epoch": r["epoch"], "main": r["main"], "members": list(r["members"]),
            "counter": r["counter"], "reply_token": r["reply_token"], "homes": dict(r.get("homes") or {}),
        }, ""

    def public_view(self):
        r = self.record
        if not r:
            return {}
        return {"epoch": r["epoch"], "main": r["main"], "members": list(r["members"]),
                "wait_s": witness_wait(r.get("wait_s", WAIT_S)),
                "counter": r["counter"], "forced": bool(r.get("forced")), "why": r.get("why") or "",
                "homes": dict(r.get("homes") or {})}


def forced_authority(candidate, prev_epoch, members, boot_id, by="owner", why="forced takeover without witness",
                     homes=None):
    """Owner-confirmed manual takeover record when no witness is reachable. Marked `forced: True`."""
    return {
        "v": 1,
        "epoch": int(prev_epoch or 0) + 1,
        "main": candidate,
        "members": sorted(set(members) | {candidate}),
        "counter": 1,
        "boot_id": str(boot_id),
        "forced": True,
        "why": str(why)[:160],
        "by": str(by)[:64],
        "homes": dict(homes or {}),
    }


# ---------- Node state machine (with own-promise rule for peer confirmation) ----------

class NodeState:
    """Pure state machine for one machine participating in Successor (used by both daemon and simulator)."""

    def __init__(self, name, boot_id, boot_mono=0.0, permit_s=PERMIT_S, stop_s=STOP_S, wait_s=WAIT_S):
        self.name = name
        self.boot_id = str(boot_id)
        self.boot_mono = float(boot_mono)
        self.permit_s = float(permit_s)
        self.stop_s = float(stop_s)
        self.local_wait_s = self.wait_s = float(wait_s)
        # Durable fields (survive crash/reboot)
        self.highest_epoch_seen = 0
        self.acting_epoch = 0       # epoch in which this node already acted as main
        # Ephemeral / monotonic-clock fields (reset on reboot)
        self.epoch = 0
        self.main = ""
        self.members = []
        self.last_ack_token = ""
        self.permit_until_mono = -1.0
        self.fence_done_mono = -1.0
        self.last_confirmed_other_mono = float(boot_mono)   # boot rule: wait WAIT_S after boot before acting as new main
        self.obs_key = None          # (epoch, counter) observed stationary at witness
        self.obs_since_mono = None
        self.required_peers = set()  # for safe member add/remove ordering

    def reboot(self, new_boot_id, now_mono):
        """Simulate crash/reboot: keep only durable state (highest_epoch_seen, acting_epoch); reset monotonic timers."""
        self.boot_id = str(new_boot_id)
        self.boot_mono = float(now_mono)
        self.permit_until_mono = -1.0
        self.fence_done_mono = float(now_mono)
        self.last_ack_token = ""
        self.last_confirmed_other_mono = float(now_mono)
        self.obs_key = None
        self.obs_since_mono = None

    def sync_view(self, view, now_mono):
        """Update local observation from a witness snapshot `(epoch, main, members, counter)`.
        Ignores stale/out-of-order responses from older epochs or counters."""
        if not isinstance(view, dict) or not view.get("epoch"):
            return
        ep = int(view["epoch"])
        cnt = int(view.get("counter") or 0)
        if ep < self.highest_epoch_seen:
            return
        if ep == self.epoch and self.obs_key is not None and ep == self.obs_key[0] and cnt < self.obs_key[1]:
            return
        if "wait_s" in view:
            self.wait_s = max(self.local_wait_s, witness_wait(view["wait_s"]))
        if ep > self.highest_epoch_seen:
            self.highest_epoch_seen = ep
            # Learning a newer epoch where someone else is main fences us immediately
            if view.get("main") != self.name:
                self.permit_until_mono = -1.0
        self.epoch = max(self.epoch, ep)
        self.main = str(view.get("main") or self.main)
        if isinstance(view.get("members"), list):
            self.members = list(view["members"])
        key = (ep, cnt)
        if key != self.obs_key:
            self.obs_key = key
            self.obs_since_mono = float(now_mono)

    def observed_wait(self, now_mono):
        if self.obs_since_mono is None:
            return 0.0
        return max(0.0, float(now_mono) - self.obs_since_mono)

    def on_witness_grant_or_renew(self, send_mono, reply, now_mono):
        """Apply a successful witness renewal or takeover grant. Permit counts from `send_mono`!"""
        ep = int(reply["epoch"])
        if ep < self.highest_epoch_seen:
            return False
        self.highest_epoch_seen = ep
        self.epoch = ep
        self.main = str(reply["main"])
        self.members = list(reply.get("members") or self.members)
        self.last_ack_token = str(reply.get("reply_token") or "")
        if self.main == self.name:
            self.permit_until_mono = float(send_mono) + self.permit_s
            self.required_peers = {m for m in self.members if m != self.name}
            return self.permit_until_mono > now_mono
        return False

    def confirm_peer(self, main_name, epoch, now_mono):
        """Peer-confirmation request from `main_name` at `epoch` (rule 1: own-promise rule)."""
        ep = int(epoch)
        if main_name == self.name:
            return False
        if ep < self.highest_epoch_seen:
            return False
        if self.main == self.name and self.is_active(now_mono):
            return False
        self.highest_epoch_seen = ep
        self.last_confirmed_other_mono = float(now_mono)
        return True

    def on_peer_confirmations(self, send_mono, epoch, confirmed_peers, all_members=None):
        """Grant a peer-confirmed permit iff EVERY other required member confirmed `(self.name, epoch)`."""
        if self.main != self.name or int(epoch) != int(self.epoch):
            return False
        needed = set(all_members if all_members is not None else self.required_peers) - {self.name}
        if not needed:
            return False  # alone with no peers: needs witness (or single-node mode)
        if needed.issubset(set(confirmed_peers)):
            self.permit_until_mono = max(self.permit_until_mono, float(send_mono) + self.permit_s)
            return True
        return False

    def own_promise_clear(self, now_mono):
        """Own-promise rule: cannot act as main until WAIT_S after last confirming another machine (or after boot,
        unless already durably acting in this exact epoch)."""
        if self.acting_epoch == self.epoch and self.epoch > 0 and self.last_confirmed_other_mono <= self.boot_mono:
            return True
        return (float(now_mono) - self.last_confirmed_other_mono) >= self.wait_s

    def is_active(self, now_mono):
        """True iff this node may currently run movable main-role services."""
        if self.main != self.name or self.epoch <= 0 or self.epoch < self.highest_epoch_seen:
            return False
        if float(now_mono) >= self.permit_until_mono:
            return False
        if not self.own_promise_clear(now_mono):
            return False
        self.acting_epoch = self.epoch
        return True

    def must_fence(self, now_mono):
        """True when a former/expired main must stop its movable role services."""
        return self.main != self.name or self.epoch < self.highest_epoch_seen or float(now_mono) >= self.permit_until_mono

    def candidate_ready(self, now_mono):
        """Can this node request takeover from the witness now?"""
        if self.main == self.name or self.name not in self.members:
            return False
        if not self.own_promise_clear(now_mono):
            return False
        # Shared restart rule: after boot, wait WAIT_S before taking over from the previous main
        if (float(now_mono) - self.boot_mono) < self.wait_s:
            return False
        return self.observed_wait(now_mono) >= self.wait_s


# ---------- Dynamic candidate ranking ----------

def candidate_ineligible_reason(m, now, copies_on=False):
    """Why machine dict `m` may not take over right now, or "" if allowed."""
    if m.get("excluded"):
        return "excluded"
    if m.get("maintenance"):
        return "in maintenance"
    if m.get("hold"):
        return "turned off on purpose"
    if m.get("role_locked"):
        return "role locked in NixOS configuration"
    if m.get("handover_busy"):
        return "hand-over in progress"
    if m.get("version_ok") is False:
        return "incompatible treehouse version"
    rec_ts = float(m.get("records_ts") or 0)
    if not m.get("records_complete") or (rec_ts and now - rec_ts > RECORDS_MAX_AGE_S):
        return "small records missing or older than 24 h"
    if m.get("disk_free_gb") is not None and float(m["disk_free_gb"]) < DISK_MIN_FREE_GB:
        return f"less than {DISK_MIN_FREE_GB:g} GB free"
    return ""


def rank_candidates(machines, now, prefer="", copies_on=False):
    """Rank candidate machines dynamically (best first).

    Order (docs/successor.md):
      1. Allowed (candidate_ineligible_reason == "")
      2. The preferred machine (`prefer`)
      3. With copies on: has a usable copy
      4. More free disk room
      5. Name (deterministic tie-break)
    Returns (ranked_allowed_list, ineligible_dict).
    """
    allowed, ineligible = [], {}
    for m in machines or ():
        name = str(m.get("name") or "")
        if not name:
            continue
        why = candidate_ineligible_reason(m, now, copies_on=copies_on)
        if why:
            ineligible[name] = why
            continue
        allowed.append(m)
    allowed.sort(key=lambda m: (
        0 if prefer and m["name"] == prefer else 1,
        0 if (copies_on and m.get("has_copy")) else 1,
        -float(m.get("disk_free_gb") or 0.0),
        m["name"],
    ))
    return allowed, ineligible


# ---------- Role vs data homes, arming fail-safe, plain-English messages ----------

def default_homes(main_machine, copies_on=False):
    """Map of service homes. With copies off, T3 stays on its own machine and is never movable."""
    return {
        "role": {"at": main_machine, "movable": True},
        "site": {"at": main_machine, "movable": True},
        "bot": {"at": main_machine, "movable": True},
        "t3": {"at": main_machine, "movable": bool(copies_on)},
    }


def movable_services(homes):
    return sorted(k for k, v in (homes or {}).items() if isinstance(v, dict) and v.get("movable"))


def effective_role(cfg, state_dir, me):
    """Runtime role when Successor is armed (active), else BOX_ROLE: watching decides nothing.

    When Successor is armed, sharedbox.conf keeps BOX_ROLE=secondary everywhere so a boot rollback to an older
    generation that doesn't read authority.json always comes up safely as secondary.
    """
    mode = str(cfg.get("SUCCESSOR_MODE") or "off").strip().lower()
    if mode != "active":
        return "secondary" if str(cfg.get("BOX_ROLE") or "").strip().lower() == "secondary" else "primary"
    path = os.path.join(state_dir, AUTHORITY_REL)
    try:
        with open(path) as f:
            auth = json.load(f)
        with open(LEASE_RUN) as f:
            lease = json.load(f)
        if isinstance(auth, dict) and isinstance(lease, dict) and me and auth.get("main") == lease.get("main") == me \
                and auth.get("epoch") == lease.get("epoch") and lease_valid(lease, "role", time.clock_gettime(time.CLOCK_BOOTTIME)):
            return "primary"
    except (OSError, ValueError, AttributeError):
        pass
    return "secondary"


def lease_valid(lease_doc, service_name, now_mono, homes=None):
    """Check `/run/sharedbox/main-lease` for `ExecCondition=sharedbox-successor may-run NAME`."""
    if homes and service_name in homes and not (homes[service_name] or {}).get("movable"):
        return True  # non-movable local service (e.g. T3 with copies off) is never gated by the main lease
    if not isinstance(lease_doc, dict):
        return False
    until, epoch = lease_doc.get("until_mono"), lease_doc.get("epoch")
    return (type(epoch) is int and epoch > 0 and type(until) in (int, float)
            and now_mono < until < math.inf)


def takeover_message(old_main, new_main, silent_time, took_time, copies_on=False, copy_gap=""):
    """Single plain-English phone message for an automatic takeover."""
    if copies_on:
        chat_line = (f"Your chats now run on {new_main}"
                     + (f"; the last {copy_gap} before {silent_time} may be missing." if copy_gap else "."))
    else:
        chat_line = f"Your chats stay on {old_main} and come back when it is on. Agents that ran there stopped."
    return (f"{old_main} stopped answering at {silent_time}. {new_main} took over at {took_time}: "
            f"the website and sign-ins work. {chat_line} Check {old_main}'s power and cables when you can.")
