"""Running things as root or as an account, limits, and the helpers every other sbadmin module uses."""

import contextlib
import fcntl
import functools
import glob
import grp
import json
import os
import pwd
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time

import sbcommon as sb
import sbfed
import sbrunning
import sbunits

SYSTEMD_DIR = sbunits.unit_dir()   # /etc/systemd/system; /etc/systemd/system.attached on NixOS
MANAGED_PROPS = {
    "CPU_WEIGHT": "CPUWeight",
    "IO_WEIGHT": "IOWeight",
    "MEMORY_LOW": "MemoryLow",
    "MEMORY_HIGH": "MemoryHigh",
    "MEMORY_MAX": "MemoryMax",
    "MEMORY_SWAP_MAX": "MemorySwapMax",
    "TASKS_MAX": "TasksMax",
}


def die(msg, code=1):
    print(f"sharedbox-admin: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd, check=True, **kw):
    return subprocess.run(cmd, check=check, **kw)


def as_user(pw, cmd, input_text=None, timeout=None):
    """Run cmd as the friend (never write into a friend's home as root)."""
    env = {"HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name,
           "PATH": "/usr/local/bin:/usr/bin:/bin",
           "XDG_RUNTIME_DIR": f"/run/user/{pw.pw_uid}",
           "SHAREDBOX_LIB": sb.LIB_DIR, "SHAREDBOX_SHARE": sb.SHARE_DIR,
           "SHAREDBOX_CONF": sb.CONF_PATH, "SHAREDBOX_STATE": sb.STATE_DIR}
    return subprocess.run(
        ["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups",
         "--reset-env", "--"] + cmd,
        input=input_text, text=True, capture_output=True, env=env, cwd=pw.pw_dir, timeout=timeout)


def daemon_reload():
    run(["systemctl", "daemon-reload"])


# ---------- limits ----------

def write_dropins(cfg, name, rec, uid):
    """The same limits for every account (friends and owner): no CPU cap, equal CPU/IO weight."""
    lim = sb.user_limits(cfg, rec)
    lines = ["# managed by sharedbox: edit with sharedbox-admin limits " + name + " (or sharedbox.conf + reapply)",
             "[Slice]"]
    for key, prop in MANAGED_PROPS.items():
        if lim.get(key):
            lines.append(f"{prop}={lim[key]}")
    lines.append("CPUQuota=")  # no CPU cap (older versions set one)
    # memory really running out: systemd-oomd stops the cgroup under this account causing it, instead of the whole
    # account stalling in reclaim (2026-11-20). Harmless where systemd-oomd isn't installed.
    if cfg.get("OOM_PRESSURE_LIMIT"):
        lines += ["ManagedOOMMemoryPressure=kill", f"ManagedOOMMemoryPressureLimit={cfg['OOM_PRESSURE_LIMIT']}"]
    d = os.path.join(SYSTEMD_DIR, f"user-{uid}.slice.d")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "60-sharedbox.conf"), "w") as f:
        f.write("\n".join(lines) + "\n")
    if rec is not None:
        write_port_rules(cfg, uid)
    # older versions: friends' user managers first in line for the OOM killer, and runtime CPU/RAM values the
    # busy-box guard set (they'd override the drop-in above until a reboot). Everyone is equal now.
    for old in (os.path.join(SYSTEMD_DIR, f"user@{uid}.service.d", "60-sharedbox.conf"),
                os.path.join(sb.RUNTIME_CONTROL, f"user-{uid}.slice.d", "50-CPUQuota.conf")):
        try:
            os.unlink(old)
        except FileNotFoundError:
            pass
    if name not in sb.boosts():  # a boost from before dynamic limits keeps its runtime values until the tick ends it
        for prop in ("MemoryHigh", "MemoryMax"):
            try:
                os.unlink(os.path.join(sb.RUNTIME_CONTROL, f"user-{uid}.slice.d", f"50-{prop}.conf"))
            except FileNotFoundError:
                pass


SHARED_SLICE = "sharedbox-shared.slice"   # sbshared.SLICE
PORTS_DROPIN = "61-sharedbox-ports.conf"


def write_port_rules(cfg, *new):
    """Friends' programs, and the group servers' (their code is anyone's to edit), can't take a port people sign in through
    (sb.service_ports): the kernel refuses the bind, also while the real service restarts or sleeps. Every account's list
    has all the others' T3 ports, so a new account changes them all. The caller reloads systemd."""
    uids = {int(r["uid"]) for r in sb.friend_users().values()} | set(new)
    for unit, own in [(f"user-{u}.slice", u) for u in sorted(uids)] + [(SHARED_SLICE, None)]:
        d = os.path.join(SYSTEMD_DIR, unit + ".d")
        os.makedirs(d, exist_ok=True)
        ports = sb.service_ports(cfg, uids - {own})
        with open(os.path.join(d, PORTS_DROPIN), "w") as f:
            f.write("\n".join(["# managed by sharedbox: ports of treehouse and of other accounts' T3", "[Slice]",
                               *(f"SocketBindDeny=tcp:{p}" for p in ports)]) + "\n")


def remove_dropins(uid):
    for d in (f"user-{uid}.slice.d", f"user@{uid}.service.d"):
        for p in (os.path.join(SYSTEMD_DIR, d, n) for n in ("60-sharedbox.conf", PORTS_DROPIN)):
            if os.path.exists(p):
                os.unlink(p)
        try:
            os.rmdir(os.path.join(SYSTEMD_DIR, d))
        except OSError:
            pass


# ---------- registry ----------

def save_registry(reg):
    """users.json, whole or not at all also after a power cut, and then the same beside it, for when the file is damaged
    later (sb.registry)."""
    sb.write_json_durable(sb.REGISTRY, reg, mode=0o644)
    sb.write_json_durable(sb.REGISTRY + ".copy", reg, mode=0o644)


ACCOUNT_LOCK = os.path.join(sb.STATE_DIR, ".accounts.lock")
_account_rlock = threading.RLock()
_account_held = threading.local()


@contextlib.contextmanager
def account_lock(wait=None):
    """Every read-modify-write of users.json holds this: the admin daemon's sign-ups, invites and friend changes,
    fed-sync's account copying, and a hand-over's changes and undo. Reentrant in a thread; flock across processes.
    Order: the fed lock first, then this one. `wait` (seconds) raises TimeoutError instead of waiting forever."""
    deadline = None if wait is None else time.time() + wait
    if not _account_rlock.acquire(timeout=-1 if wait is None else wait):
        raise TimeoutError("the account records are busy")
    try:
        depth = getattr(_account_held, "depth", 0)
        if depth == 0:
            f = os.fdopen(sb.open_lock(ACCOUNT_LOCK), "r+")
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if deadline else 0))
                    break
                except BlockingIOError:
                    if time.time() >= deadline:
                        f.close()
                        raise TimeoutError("the account records are busy") from None
                    time.sleep(0.2)
            _account_held.f = f
        _account_held.depth = depth + 1
        try:
            yield
        finally:
            _account_held.depth -= 1
            if _account_held.depth == 0:
                fcntl.flock(_account_held.f, fcntl.LOCK_UN)
                _account_held.f.close()
    finally:
        _account_rlock.release()


def accounts_locked(fn):
    @functools.wraps(fn)
    def locked(*a, **kw):
        with account_lock():
            return fn(*a, **kw)
    return locked


PAUSE_LONG_S = 600  # a hand-over waiting longer than this is stuck on the other machine, not just running


def account_changes_paused(lockout=False):
    """While this machine hands the main role over, its accounts must not change (the new main machine took a copy
    of them): a finished sentence for whoever asked, or "". lockout: a suspend or removal, which may not wait: after
    a long wait it names the one way out and what it costs."""
    hs = handover_state()
    if hs.get("pending") or hs.get("stepping"):
        to = hs.get("to") or "another machine"
        if not hs.get("stepping") and time.time() - float(hs.get("started") or hs.get("at") or 0) > PAUSE_LONG_S:
            msg = (f"The main machine has been moving to {to} for a while and {to} hasn't confirmed it yet, so "
                   f"accounts can't change here. box machines shows where it stands; if {to} is gone for good, the "
                   "owner can give the hand-over up with box machines main --abandon.")
            if lockout and (hs.get("asked") or hs.get("accepted")):
                msg += (f" To lock someone out now while {to} can't be reached: box machines main "
                        f"{to} --abandon --force, then try again. If {to} took over after all, this machine steps down when {to} is "
                        f"back, and every account change made here meanwhile, this one too, has to be redone on {to}.")
            return msg
        return (f"The main machine is moving to {to} right now, so accounts can't change here. Try again in a few "
                "minutes.")
    return ""


def require_friend(name):
    reg = sb.registry()
    if name not in reg["users"]:
        die(f"{name} is not a sharedbox user")
    return reg, reg["users"][name]


def next_uid(cfg, reg=None):
    """The next account number, never one that was used before: the linked machines keep a removed friend's account and files
    under it, and would refuse a new friend with the same number. last_uid in users.json remembers it, and the
    linked machines' rosters know the ones removed before that was kept."""
    lo, hi = sb.cfg_int(cfg, "FRIEND_UID_MIN"), sb.cfg_int(cfg, "FRIEND_UID_MAX")
    reg = sb.registry() if reg is None else reg
    used = {p.pw_uid for p in pwd.getpwall()} | {g.gr_gid for g in grp.getgrall()} | {int(reg.get("last_uid") or 0)}
    for doc in fed_state()["docs"].values():
        users = doc.get("users") if isinstance(doc, dict) else None
        used |= {u["uid"] for u in (users or {}).values() if isinstance(u, dict) and isinstance(u.get("uid"), int)}
    uid = max([lo - 1, *(u for u in used if lo <= u <= hi)]) + 1
    if uid <= hi:
        return uid
    raise RuntimeError("no free uid in friend range")


def read_untrusted(path, uid, limit=64 << 10):
    """Read a small regular file owned by `uid` from a directory others can write.

    No symlinks (O_NOFOLLOW), no FIFOs/devices (O_NONBLOCK + S_ISREG), no hardlinks to
    someone else's file (owner + link count checked on the opened fd). None if anything is off.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1:
            return None
        return f.read(limit + 1)[:limit].decode(errors="replace")


def admin_uids(cfg):
    out = {}
    for name in sb.admin_users(cfg):
        try:
            out[pwd.getpwnam(name).pw_uid] = name
        except KeyError:
            pass
    return out


def _secure_dir(path, mode, owner=0):
    os.makedirs(path, mode=mode, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"{path} is not a directory")
    if st.st_uid != owner or stat.S_IMODE(st.st_mode) != mode:
        os.chown(path, owner, 0)
        os.chmod(path, mode)


SKILL_PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")


def share_skill(req, user):
    """Publish (or withdraw) an admin's skill in the machine-wide catalog, SKILLS_SHARED/<name>.

    The request carries the files' text (never a path root would open). Users only ever get a
    read-only copy; installing it is each user's own `box skills add`.
    """
    name = str(req.get("name") or "")
    if not re.match(sb.SKILL_NAME_RE, name):
        return {"ok": False, "error": "bad skill name"}
    _secure_dir(sb.SKILLS_SHARED, 0o755)
    dest = os.path.join(sb.SKILLS_SHARED, name)
    if req["action"] == "unshare-skill":
        meta = sb.read_json(os.path.join(dest, ".sharedbox.json"), {}) or {}
        if not os.path.isdir(dest):
            return {"ok": False, "error": f"{name} isn't a shared skill"}
        subprocess.run(["rm", "-rf", "--one-file-system", dest], check=True)
        sb.log_event("skill_unshared", user, skill=name, was_by=meta.get("by"))
        return {"ok": True, "message": f"removed {name} from the catalog (installed copies now dangle; "
                                       "`box skills rm` cleans them up)"}
    files = req.get("files")
    if not isinstance(files, dict) or "SKILL.md" not in files or len(files) > sb.SKILL_MAX_FILES:
        return {"ok": False, "error": f"need a SKILL.md and at most {sb.SKILL_MAX_FILES} files"}
    total = 0
    for rel, f in files.items():
        parts = str(rel).split("/")
        if len(parts) > 4 or not all(SKILL_PART_RE.match(x) for x in parts) or not isinstance(f, dict) \
                or not isinstance(f.get("text"), str):
            return {"ok": False, "error": f"bad file entry {str(rel)[:80]!r}"}
        total += len(f["text"].encode())
    if total > sb.SKILL_MAX_BYTES:
        return {"ok": False, "error": f"too big ({total} bytes > {sb.SKILL_MAX_BYTES})"}
    m = re.search(r"^name:\s*['\"]?([^'\"\n]+?)['\"]?\s*$", files["SKILL.md"]["text"].split("\n---", 1)[0], re.M)
    if not files["SKILL.md"]["text"].startswith("---") or not m or m.group(1) != name:
        return {"ok": False, "error": f"SKILL.md needs front matter with `name: {name}` (matching the folder)"}
    tmp = os.path.join(sb.SKILLS_SHARED, f".{name}.{secrets.token_hex(4)}")
    os.mkdir(tmp, 0o755)
    try:
        for rel, f in files.items():
            p = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(p), mode=0o755, exist_ok=True)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755 if f.get("exec") else 0o644)
            with os.fdopen(fd, "w") as out:
                out.write(f["text"])
        sb.write_json(os.path.join(tmp, ".sharedbox.json"), {"by": user, "at": int(time.time())})
        old = None
        if os.path.lexists(dest):
            old = f"{tmp}.old"
            os.rename(dest, old)
        os.rename(tmp, dest)
        if old:
            subprocess.run(["rm", "-rf", "--one-file-system", old], check=False)
    except BaseException:
        subprocess.run(["rm", "-rf", "--one-file-system", tmp], check=False)
        raise
    sb.log_event("skill_shared", user, skill=name, files=len(files), bytes=total)
    return {"ok": True, "message": f"{name} is in the catalog for everyone (`box skills`); "
                                   f"people install it with `box skills add {name}`"}


def drop_entries(directory, pattern="*.json"):
    """Paths in a world-writable drop dir, after clearing out anything that isn't a plain file: a directory or
    other odd entry named *.json can't be unlinked, would sit there forever and keep re-triggering the path unit
    (it once stopped all joins/logins/box shared). Empty dirs are removed; anything else is moved aside."""
    out = []
    for path in sorted(glob.glob(os.path.join(directory, pattern))):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            out.append(path)
            continue
        try:
            os.rmdir(path)
        except OSError:
            jail = os.path.join(sb.STATE_DIR, "drop-quarantine")
            os.makedirs(jail, mode=0o700, exist_ok=True)
            try:
                os.rename(path, os.path.join(jail, f"{int(time.time())}-{os.path.basename(path)}.bad"))
            except OSError as e:
                print(f"can't clear {path}: {e!r}", file=sys.stderr)
        sb.log_event("drop_junk_removed", None, uid=st.st_uid, name=os.path.basename(path)[:80])
    return out


def shared_uids(cfg):
    """uid -> name of everyone who may manage shared servers: active friends and ADMIN_USERS."""
    out = {r["uid"]: n for n, r in sb.friend_users().items() if r.get("status", "active") == "active"}
    out.update(admin_uids(cfg))
    return out


# Every token is 32 random bytes, handed out once and stored only as sha256 in GATE_DIR/<kind>/<hash>.json
# (0640 root:sharedbox). Only root mints or consumes them; the gate and web only read, so neither a friend
# nor a compromised web/gate process can forge an invite.


def gate_dirs():
    gid = grp.getgrnam(sb.load_config()["SERVICE_USER"]).gr_gid
    for d in [sb.GATE_DIR] + [os.path.join(sb.GATE_DIR, k) for k in sb.GATE_KINDS]:
        os.makedirs(d, mode=0o750, exist_ok=True)
        st = os.lstat(d)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"{d} is not a directory")
        if (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (0, gid, 0o750):
            os.chown(d, 0, gid)
            os.chmod(d, 0o750)
    return gid


def gate_mint(kind, ttl, **fields):
    """Create a token of `kind`; returns (token, hash). The token itself is never stored."""
    gid = gate_dirs()
    tok = secrets.token_urlsafe(32)
    h = sb.token_hash(tok)
    now = int(time.time())
    sb.write_json(sb.gate_path(kind, h), dict(fields, hash=h, created=now, expires=now + int(ttl)),
                  mode=0o640, owner=(0, gid))
    return tok, h


def gate_consume(kind, tok):
    """Single use: the record if `tok` is live, deleted in the same step (only root does this)."""
    rec, h = sb.gate_lookup(kind, tok)
    if not rec:
        return None
    try:
        os.unlink(sb.gate_path(kind, h))
    except FileNotFoundError:
        return None
    return rec


def gate_delete(kind, pred):
    n = 0
    for h, rec in sb.gate_records(kind):
        if pred(h, rec):
            try:
                os.unlink(sb.gate_path(kind, h))
                n += 1
            except FileNotFoundError:
                pass
    return n


def gate_prune():
    now = time.time()
    for kind in sb.GATE_KINDS:
        gate_delete(kind, lambda h, r: float(r.get("expires", 0) or 0) < now)


def box_portal(pw, args, input_text=None):
    try:  # runs the friend's own binaries (their PATH), so never wait on them forever
        r = as_user(pw, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_portal", *args],
                    input_text=input_text, timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "that took too long; try again"}
    for line in reversed((r.stdout or "").splitlines()):
        try:
            out = json.loads(line)
        except ValueError:
            continue
        if isinstance(out, dict):
            return out
    return {"ok": False, "error": "internal error; ask the owner"}


def t3_https():
    """Make sure every T3 here is served over https on the Tailscale name (sharedbox-janitor t3-https). Cheap when
    nothing is missing; never fails the caller."""
    try:
        subprocess.run(["/usr/local/sbin/sharedbox-janitor", "t3-https"], capture_output=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass


def owner_t3_user(cfg):
    return sb.owner_account(cfg)


def running_all(cfg):
    """The owner Running tab: what runs for every account on the machine (root reads container names too)."""
    accts = []
    for name, (uid, rec) in sorted(sb.limited_accounts(cfg).items()):
        try:
            home = pwd.getpwnam(name).pw_dir
        except KeyError:
            continue
        try:
            items = sbrunning.running(uid, home)
        except Exception as e:  # noqa: BLE001 - one account's odd files never hide everyone else
            print(f"running {name}: {e!r}", file=sys.stderr)
            items = []
        try:
            sbrunning.with_meta(items, home, uid)
        except Exception as e:  # noqa: BLE001
            print(f"running meta {name}: {e!r}", file=sys.stderr)
        keep = ("kind", "name", "detail", "mem", "age", "cpu_usec", "pids", "key", "stop", "about", "keep", "exec",
                "importance", "project")
        accts.append({"user": name, "mem": sum(i["mem"] for i in items),
                      "items": [{k: i.get(k) for k in keep if k in i} for i in items]})
    return {"ok": True, "accounts": sorted(accts, key=lambda a: -a["mem"]),
            "limits": {k: v for k, v in sb.user_limits(cfg).items() if k.startswith("MEMORY")}}


def start_update(cfg, by):
    """Install the newest treehouse release, detached (it restarts the services that asked for it)."""
    st = sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {}
    if st.get("state") == "running" and time.time() - float(st.get("started") or 0) < 1800:
        return {"ok": True, "message": "An update is already running. Refresh in a minute."}
    r = run(["systemd-run", f"--unit=sharedbox-update-{int(time.time())}", "--collect", "--quiet",
             os.path.join(sb.LIB_DIR, "sharedbox-update"), str(by)], check=False, capture_output=True, text=True)
    if r.returncode != 0:
        return {"ok": False, "error": "couldn't start the update: " + (r.stderr or "")[-200:]}
    sb.log_event("treehouse_update_started", by)
    return {"ok": True, "message": "Updating treehouse. This page may blink for a few seconds; refresh in a minute."}


def fmt_t(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts or 0))) if ts else "-"


def add_notice(user, kind, text):
    """A line for that user's agents (`box status` advice), next to sharedbox-tools' agent-update notices.
    0640 root:<user's group>, so other friends can't read it."""
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return
    d = os.path.join(sb.USER_STATE, user)
    os.makedirs(d, mode=0o755, exist_ok=True)
    if os.path.islink(d):
        return
    path = os.path.join(d, "notices.json")
    prev = [n for n in (sb.read_json(path, []) or []) if isinstance(n, dict)
            and time.time() - n.get("ts", 0) < 30 * 86400]
    prev.append({"kind": kind, "text": sb.printable(text)[:400], "ts": int(time.time())})
    sb.write_json(path, prev, mode=0o640, owner=(0, pw.pw_gid))


FED_KEY = os.path.join(sbfed.FED_ETC, "box_ed25519")
FED_SIGNERS = os.path.join(sbfed.FED_ETC, "allowed_signers")

FED_STATE = os.path.join(sb.STATE_DIR, sbfed.STATE_REL)


def fed_me(cfg):
    return sbfed.self_name(sb.boxes(cfg), sb.tailscale_ip4(), socket.gethostname())


def fed_state():
    st = sb.read_json(FED_STATE, {}) or {}
    for k in ("serial", "docs", "applied", "linked", "log"):
        st.setdefault(k, {} if k != "log" else [])
    return st


HANDOVER_STATE = os.path.join(sb.STATE_DIR, sbfed.HANDOVER_STATE_REL)


def handover_state():
    st = sb.read_json(HANDOVER_STATE, {}) or {}
    return st if isinstance(st, dict) else {}


def save_handover_state(hs):
    sb.write_json(HANDOVER_STATE, hs, mode=0o600)
