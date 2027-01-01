"""Backups that look after themselves (BACKUP_AUTO=on, `box backup auto on|off`), used by lib/sharedbox-backup, which
does the backing up. This module picks where the backups go, sets up both ends, checks there is room before anything
is sent, test-restores every week, and keeps a copy of a second drive's password on another machine.

BACKUP_AUTO:
- on:    what new installs start with (etc/sharedbox.conf). With no BACKUP_DIR yet, every hourly run looks for a place:
         a second drive here (pick_drive), else a linked machine (BOXES) that has one and is also set to on.
- off:   nothing is looked for or tested, and this machine takes no new machine's backups by itself.
- empty: a machine from before this setting, which nobody asked: the same as off. Backups set up by hand
         (BACKUP_DIR, BACKUP_SERVE_DIR) run in every case exactly as they did.

Root on one machine asks root on another over the channel that turns machines on and off (lib/sbpower.py, op
"backup"): a request signed by its roster key, checked by sharedbox-admin. The answer is signed too (any account on
the other machine could hold the dashboard's port while the dashboard is down), and a secret in either direction is
sealed for the receiving root with openssl, because the web process in between only passes messages on.

Functions take `bk`, the sharedbox-backup module: it is a program without .py, so it can't be imported by name."""

import contextlib
import fnmatch
import hashlib
import json
import os
import pwd
import random
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse

if __name__ == "__main__":   # `python3 -I` leaves this folder out
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbcommon as sb  # noqa: E402
import sbfed  # noqa: E402
import sbpower  # noqa: E402
import sbt3guard  # noqa: E402

GB = 1 << 30
FOLDER = "treehouse-backups"           # made at the top of the chosen drive: own-<this machine>/ and machines/
FILESYSTEMS = ("ext4", "xfs", "btrfs", "f2fs")
# places on a second drive that belong to the system or come and go
NOT_FOR_BACKUPS = ("/boot", "/efi", "/nix", "/usr", "/var", "/etc", "/home", "/root", "/srv", "/tmp", "/run", "/media",
                   "/proc", "/sys", "/dev", "/old-os")
FULL_PCT = 15                          # a drive with less than this free isn't picked
KEPT_ETC = "/etc/sharedbox/backup-kept"    # root 0700: <machine>.json, passwords of other machines' own backup drives
T3_COPIES = "/var/lib/sharedbox/backup-t3"   # <account>/statev2.sqlite, inside what is backed up
T3_DB = ".t3/userdata/statev2.sqlite"
TEST_DIR = "/var/cache/sharedbox-backup-test"   # outside what is backed up; root 0700, emptied after every test
TEST_EVERY = 7 * 86400
TEST_AGAIN = 86400                     # after a failed test
TEST_FILES = 20
TEST_FILE_MAX = 20 << 20
TEST_TOTAL_MAX = 100 << 20


def mode(cfg):
    v = str(cfg.get("BACKUP_AUTO") or "").strip().lower()
    return "on" if v in ("on", "1", "yes", "true") else "off" if v else ""


def on(cfg):
    return mode(cfg) == "on"


# ---------- the one line people see ----------

def ago(ts, now):
    d = max(0, now - ts)
    for name, s in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if d >= s:
            n = int(d // s)
            return f"{n} {name}{'s' if n != 1 else ''} ago"
    return "just now"


def tested(st):
    """The last restore test, if it was of the place the backups go to now."""
    t = st.get("test")
    return t if isinstance(t, dict) and t.get("repo") == st.get("repo") else {}


def line(cfg, st, now=None):
    """`box backup`'s first line and the dashboard's: the last backup and the last test restore, or off."""
    now = now or time.time()
    if not str(cfg.get("BACKUP_DIR") or "").strip():
        return "Backups: on, waiting for somewhere to put them" if on(cfg) else "Backups: off"
    out = "Backups: last one " + (ago(st["last_ok"], now) if st.get("last_ok") else "never")
    t = tested(st)
    if t.get("ok") is False:
        out += f", the test restore {ago(t['ts'], now)} failed"
    elif t.get("good"):
        out += f", last test restore worked {ago(t['good'], now)}"
    elif on(cfg):
        out += ", not test-restored yet"
    return out


def test_text(t):
    if t.get("skipped"):
        return f"The test restore couldn't be made: {t['skipped']}. It is tried again with the next backup."
    if t.get("ok"):
        return (f"The test restore worked: {t['files']} files" + (" and T3's database" if t.get("t3") else "")
                + " came back the same.")
    return f"The test restore failed: {t.get('error')}. These backups may not be usable; the next test is tomorrow."


def notes(cfg, st, now=None):
    """What `box backup` says under the first line: each thing once, and only what there is to know."""
    if not str(cfg.get("BACKUP_DIR") or "").strip():
        why = (st.get("auto") or {}).get("why")
        return [f"Nowhere to back up to yet: {why}. Checked again every hour."] if on(cfg) and why else []
    out, t = [], tested(st)
    first = first_started(cfg, st)
    if first:
        out.append(f"The first backup to {first['to']} started {ago(first['since'], now or time.time())}. It sends "
                   "everything, so it can take hours.")
    if t.get("skipped") or t.get("ok") is False:
        out.append(test_text(t))
    p = st.get("pass") or {}
    if p.get("on"):
        out.append("The password that opens this backup is also kept on " + ", ".join(p["on"]) + ".")
    elif pass_untold(st):
        out.append("The password that opens this backup is only on this machine's system drive. If that drive dies, "
                   "the backup can't be opened: the owner dashboard shows it, to keep somewhere else.")
    return out


# ---------- how much there is to back up, and how much room there is ----------

def margin(total):
    """What always stays free on a drive that holds backups: 10% of it, at least 10 GB."""
    return max(10 * GB, total // 10)


def gb(n):
    if 0 < n < 1e9:
        return f"{max(1, round(n / 1e6))} MB"
    return f"{max(0, n) / 1e9:.1f} GB" if n < 100e9 else f"{n / 1e9:.0f} GB"


def excluder(patterns):
    """fn(path) -> left out of the backup? restic's rules for the patterns used here: one with a leading / matches
    that path step by step, one without a / matches a name anywhere. Others are ignored (the estimate is then high)."""
    names, paths = [], {}
    for p in patterns:
        p = p.rstrip("/")
        if p.startswith("/"):
            parts = p[1:].split("/")
            paths.setdefault(len(parts), []).append(parts)
        elif p and "/" not in p and not p.startswith("!"):
            names.append(re.compile(fnmatch.translate(p)))

    def match(path):
        base = os.path.basename(path)
        if any(r.match(base) for r in names):
            return True
        parts = path[1:].split("/")
        return any(all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, want)) for want in paths.get(len(parts), ()))
    return match


CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def cache_folder(path):
    try:
        with open(os.path.join(path, "CACHEDIR.TAG"), "rb") as f:
            return f.read(len(CACHE_TAG)) == CACHE_TAG
    except OSError:
        return False


def estimate(paths, patterns):
    """Bytes a first backup would send at most: every file restic would read, before it compresses or finds
    duplicates. Follows no links and stays on each path's own filesystem, as the backup does."""
    out, links, left_out = 0, set(), excluder(patterns)
    for top in paths:
        try:
            dev = os.lstat(top).st_dev
        except OSError:
            continue
        stack = [top]
        while stack:
            d = stack.pop()
            if left_out(d) or cache_folder(d):
                continue
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev == dev:
                        stack.append(e.path)
                elif stat.S_ISREG(st.st_mode) and not left_out(e.path):
                    if st.st_nlink > 1:
                        if (st.st_dev, st.st_ino) in links:
                            continue
                        links.add((st.st_dev, st.st_ino))
                    out += min(st.st_size, st.st_blocks * 512)
    return out


def needed(bk, cfg, st, now):
    """The first backup's size, worked out at most once a day (it walks every home)."""
    if st.get("need") is None or now - float(st.get("need_at") or 0) > 86400:
        c = bk.config(cfg)
        st.update(need=estimate(c["paths"], bk.excludes(c["repo"] or "/nonexistent")), need_at=int(now))
        bk.save(st)
    return int(st["need"])


def free_total(path):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    v = os.statvfs(path)
    return v.f_bavail * v.f_frsize, v.f_blocks * v.f_frsize


def first_backup(st, repo):
    """Whether nothing from here has reached `repo` yet (states from before `sent_to` kept the last good one's)."""
    return st.get("sent_to", st.get("repo") if st.get("last_ok") else "") != repo


def first_started(cfg, st):
    """{repo, to, since} of the first backup to the place the backups go to now, until one has got there; else {}."""
    f = st.get("first")
    return f if isinstance(f, dict) and f.get("repo") == str(cfg.get("BACKUP_DIR") or "").strip() else {}


def no_room(bk, cfg, st, repo, kind, now, ask=None):
    """Why this backup must not start, or "": the first one wouldn't fit, or (automatic backups) the drive is down to
    what must stay free. An answer that can't be had stops nothing: the keeping machine's server has its own limit."""
    first = first_backup(st, repo)
    if kind not in ("local", "rest") or not (first or on(cfg)):
        return ""
    need = needed(bk, cfg, st, now) if first else 0
    if kind == "local":
        free, total = free_total(repo)
        room = free - margin(total)
        place = repo
    else:
        place = bk.where(repo, cfg)
        res = (ask or ask_peer)(cfg, place, "room", need=need) if place in sb.boxes(cfg) else {}
        if not isinstance(res.get("room"), int):
            return ""
        room = res["room"]
        if res.get("limited") and (room <= 0 or need > room):
            return f"the backup storage limit at {place} leaves {gb(room)} for this backup. Nothing was sent"
    if need > room:
        return (f"not enough room at {place}: the first backup needs up to {gb(need)}, and {gb(room)} can be used there "
                "(a tenth of the drive always stays free). Nothing was sent")
    if room <= 0:
        return f"no room left at {place} (a tenth of the drive always stays free). Nothing was sent"
    return ""


# ---------- a second drive on this machine ----------

def flag(v):
    return v in (True, 1, "1")


def drive_tree(lsblk):
    """({device path: {names of the physical drives under it}}, {drive: its lsblk row}, [(mount point, row)])."""
    under, disks, mounts = {}, {}, []

    def walk(row, top):
        under.setdefault(row.get("path"), set()).add(top)
        for m in row.get("mountpoints") or []:
            if m:
                mounts.append((m, row))
        for c in row.get("children") or []:
            walk(c, top)
    for d in lsblk.get("blockdevices") or []:
        if d.get("type") == "disk":
            disks[d["name"]] = d
            walk(d, d["name"])
    return under, disks, list({m: (m, r) for m, r in mounts}.values())


def permanent(fstab):
    """Mount points /etc/fstab mounts at every start (NixOS writes its fileSystems there)."""
    out = set()
    for ln in fstab.splitlines():
        p = ln.split()
        if len(p) >= 4 and not p[0].startswith("#") and "noauto" not in p[3].split(","):
            out.add(p[1])
    return out


def judge_drives(lsblk, fstab, data_devices, usage, owner_ok, need):
    """([mount points that can take `need` bytes of backups, most room first], [why each other one can't]).
    data_devices: the device behind each folder that is backed up. usage(mount) -> (free, total)."""
    under, disks, mounts = drive_tree(lsblk)
    if not all(d in under for d in data_devices):
        return [], ["it can't be told which drive this machine's files are on"]
    data = set().union(*(under[d] for d in data_devices))
    keep = permanent(fstab)
    good, why = [], []
    for m, row in sorted(mounts, key=lambda x: x[0]):
        drives = under[row.get("path")]
        if row.get("fstype") not in FILESYSTEMS or m == "/" or m.startswith("[") \
                or any(m == x or m.startswith(x + "/") for x in NOT_FOR_BACKUPS):
            continue
        if drives & data:
            why.append(f"{m} is on the same drive as the files")
        elif any(flag(disks[d].get("rm")) or flag(disks[d].get("hotplug")) or disks[d].get("tran") == "usb"
                 for d in drives):
            why.append(f"{m} is on a removable drive")
        elif m not in keep:
            why.append(f"{m} isn't mounted at every start")
        elif not re.fullmatch(r"/[A-Za-z0-9._/@+-]*", m) or not owner_ok(m):
            why.append(f"other accounts can write to {m} itself")
        else:
            free, total = usage(m)
            room = free - margin(total)
            if free * 100 < total * FULL_PCT or room <= 0:
                why.append(f"{m} is nearly full")
            elif room < need:
                why.append(f"{m} has {gb(room)} to use, and up to {gb(need)} is needed")
            else:
                good.append((room, m))
    return [m for _r, m in sorted(good, reverse=True)], why


def top_is_safe(cfg):
    """The top folder of a drive belongs to root or the owner, and no other account can put or rename things in it."""
    owners = {0}
    for n in sb.admin_users(cfg):
        with contextlib.suppress(KeyError):
            owners.add(pwd.getpwnam(n).pw_uid)

    def ok(m):
        try:
            st = os.stat(m)
        except OSError:
            return False
        return st.st_uid in owners and not st.st_mode & 0o022
    return ok


def pick_drive(bk, cfg, need, run=subprocess.run):
    """(mount point or "", [reasons])."""
    try:
        r = run(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,RM,HOTPLUG,TRAN,FSTYPE,MOUNTPOINTS"],
                capture_output=True, text=True, timeout=30)
        tree = json.loads(r.stdout)
        devices = set()
        for p in ["/"] + [p for p in bk.config(cfg)["paths"] if os.path.exists(p)]:
            r = run(["findmnt", "-n", "-o", "SOURCE", "--target", p], capture_output=True, text=True, timeout=30)
            devices.add(re.sub(r"\[.*\]$", "", (r.stdout.strip().splitlines() or [""])[-1]))
        with open("/etc/fstab") as f:
            fstab = f.read()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return "", [f"the drives can't be listed ({type(e).__name__})"]
    good, why = judge_drives(tree, fstab, devices, free_total, top_is_safe(cfg), need)
    return (good[0] if good else ""), why


def make_folder(mount):
    """<drive>/treehouse-backups, root's own."""
    d = os.path.join(mount, FOLDER)
    with contextlib.suppress(FileExistsError):
        os.mkdir(d, 0o755)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise ValueError(f"{d} is there already and isn't treehouse's")
    return d


# ---------- finding a place (every hourly run while there is none) ----------

def find_place(bk, cfg, now, run=subprocess.run, ask=None, pick=None):
    """Set up where this machine's backups go, if there is anywhere. Returns the config to go on with. The reason
    there is none is kept for `box backup` (state `auto`), and is never an error: nothing that worked has stopped."""
    ask = ask or ask_peer
    st = bk.load()
    need = needed(bk, cfg, st, now)
    me, why = bk.this_machine(), []
    try:
        mount, reasons = (pick or pick_drive)(bk, cfg, need, run)
        why += reasons
        if mount:
            repo = own_folder(bk, cfg, make_folder(mount), me, ask, run)
            sb.set_config({"BACKUP_DIR": repo})
            return placed(bk, repo, repo)
        if not reasons:
            why.append("no second drive here")
        offers = []
        for peer in sb.boxes(cfg):
            if peer != me:
                r = ask(cfg, peer, "room", need=need)
                if not r.get("auto"):
                    why.append(f"{peer}: " + (r.get("error") or "automatic backups are off there"))
                elif not r.get("room") or r["room"] < need:
                    why.append(f"{peer}: " + (r.get("why") or f"{gb(r.get('room') or 0)} to use there, and up to "
                                                              f"{gb(need)} is needed"))
                else:
                    offers.append((r["room"], peer))
        for _room, peer in sorted(offers, reverse=True):
            with own_seal() as s:
                r = ask(cfg, peer, "join", need=need, cert=s.cert)
                if r.get("sealed"):
                    bk.use_remote(s.open(r["sealed"]), peer, run)
                    return placed(bk, bk.config()["repo"], peer)
            why.append(f"{peer}: {r.get('error') or 'no answer'}")
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        why.append(str(e))
    st = bk.load()
    st["auto"] = {"ts": int(now), "why": "; ".join(why)[:600]}
    bk.save(st)
    return cfg


def placed(bk, repo, to):
    st = bk.load()
    st.update(auto={"repo": repo}, error="", sent_to="")
    st.pop("last_ok", None)     # of another place, before: nothing has reached this one yet
    bk.save(st)
    sb.log_event("backup_auto_set", None, to=to)
    return sb.load_config(sb.CONF_PATH)


def own_folder(bk, cfg, base, me, ask, run):
    """The folder for this machine's own backups on that drive. A repository from before (this machine was installed
    again) is carried on with when its password is here or on a linked machine; else it is left alone."""
    for n in range(1, 10):
        repo = os.path.join(base, f"own-{me}" + (f"-{n}" if n > 1 else ""))
        if not os.path.exists(os.path.join(repo, "config")):
            if not os.path.exists(repo) or not os.listdir(repo):
                return repo
        elif os.path.exists(bk.PASS_FILE) and opens(bk, repo, run):
            return repo
        elif not os.path.exists(bk.PASS_FILE) and fetch_pass(bk, cfg, repo, ask, run):
            return repo
    raise ValueError(f"{base} is full of folders that aren't this machine's")


def opens(bk, repo, run, password=None):
    env = bk.restic_env(repo)
    if password:
        env.pop("RESTIC_PASSWORD_FILE", None)
        env["RESTIC_PASSWORD"] = password
    return run([bk.ensure_restic(run), "cat", "config", "--no-lock"], env=env, capture_output=True,
               text=True, timeout=120).returncode == 0


# ---------- asking another machine ----------

class Seal:
    """A key pair of this root's; what another machine sealed with `cert` only opens here."""

    def __init__(self, folder):
        self.key, self.crt = os.path.join(folder, "seal.key"), os.path.join(folder, "seal.crt")
        if not os.path.exists(self.crt):
            openssl(["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "3650",
                     "-subj", "/CN=treehouse-backup", "-keyout", self.key, "-out", self.crt])
            os.chmod(self.key, 0o600)
        with open(self.crt) as f:
            self.cert = f.read()

    def open(self, sealed):
        return openssl(["cms", "-decrypt", "-inform", "PEM", "-recip", self.crt, "-inkey", self.key], str(sealed))


@contextlib.contextmanager
def own_seal():
    with tempfile.TemporaryDirectory(prefix="sb-seal-") as d:
        yield Seal(d)


def openssl(args, text=""):
    exe = shutil.which("openssl")
    if not exe:
        raise ValueError("openssl is missing here (it comes with treehouse's NixOS module: update treehouse)")
    r = subprocess.run([exe, *args], input=text, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise ValueError(f"openssl {args[0]} failed: {r.stderr.strip()[-150:]}")
    return r.stdout


def seal(cert, text):
    if not re.fullmatch(r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]{100,4000}-----END CERTIFICATE-----\n?",
                        str(cert or "")):
        raise ValueError("that isn't a certificate to seal for")
    with tempfile.NamedTemporaryFile("w", suffix=".crt") as f:
        f.write(cert)
        f.flush()
        return openssl(["cms", "-encrypt", "-binary", "-aes-256-cbc", "-outform", "PEM", f.name], text)


def ask_peer(cfg, peer, step, **args):
    """Root on `peer` does `step` (peer_step); its answer, or {"error"}. Only an answer signed by that machine, to
    this very question, counts."""
    import sbadmincore
    from sbadminpower import power_ask
    qid = secrets.token_hex(16)
    res = power_ask(cfg, peer, "backup", dict(args, step=step, id=qid), timeout=90)
    if not res.get("ok"):
        err = str(res.get("error") or "no answer").removeprefix(f"{peer}: ")
        return {"error": "it needs a treehouse update first" if err == "unknown request" else err}
    doc, why = sbfed.unwire(res.get("signed"), sbadmincore.FED_SIGNERS, peer, sbpower.NAMESPACE)
    if not isinstance(doc, dict) or (doc.get("kind"), doc.get("id"), doc.get("from")) != ("backup-answer", qid, peer):
        return {"error": why or "its answer isn't for this question"}
    return doc["answer"] if isinstance(doc.get("answer"), dict) else {"error": "a strange answer"}


def answer_peer(bk, cfg, me, frm, args, by, run=subprocess.run):
    """The other end of ask_peer (sharedbox-admin has checked who asks): {ok, signed}."""
    import sbadmincore
    try:
        res = peer_step(bk, cfg, frm, args, by, run)
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        res = {"error": str(e)}
    doc = {"v": 1, "kind": "backup-answer", "from": me, "id": str(args.get("id") or "")[:64], "answer": res}
    return {"ok": True, "signed": sbfed.wire(doc, sbadmincore.FED_KEY, sbpower.NAMESPACE)}


def peer_step(bk, cfg, frm, args, by, run=subprocess.run, pick=None):
    step = args.get("step")
    need = args.get("need") if isinstance(args.get("need"), int) and args["need"] >= 0 else 0
    if step == "room":
        if not on(cfg) and frm not in bk.machines():
            return {"auto": False}
        room, _d, why = room_here(bk, cfg, frm, need, run, pick)
        return {"auto": on(cfg), "room": room, "why": why, "limited": why == LIMIT_REASON}
    if step == "join":
        return {"sealed": seal(args.get("cert"), take_machine(bk, cfg, frm, need, run, pick))}
    if step == "auto":
        return {"message": switch(bk, bool(args.get("on")), by, run)}
    if step == "every":
        return {"message": set_every(bk, args.get("hours"), args.get("at"), by)}
    if step == "keep":
        return {"message": set_keep(bk, args.get("what"), by)}
    if step == "cert":
        os.makedirs(KEPT_ETC, mode=0o700, exist_ok=True)
        return {"cert": Seal(KEPT_ETC).cert}
    if step == "keep-pass":
        keep_pass(bk, frm, json.loads(Seal(KEPT_ETC).open(args.get("sealed"))))
        return {"kept": True}
    if step == "give-pass":
        return {"sealed": seal(args.get("cert"), json.dumps(kept_passes(bk, frm)))}
    raise ValueError("it needs a treehouse update first")


# ---------- keeping other machines' backups ----------

LIMIT_REASON = "the backup storage limit leaves too little room"


def room_here(bk, cfg, frm, need, run=subprocess.run, pick=None):
    """(bytes `frm` can still send here, the folder, why there is none). What was promised to other machines, and to
    this machine's own first backup, before it arrived counts as used: two that ask within the same hour both fit."""
    d = bk.serve_dir(cfg)
    if d:
        if not bk.serve_mounted():
            return 0, d, "its backup drive isn't mounted"
    elif bk.serve_state().get("on") is False:
        return 0, "", "keeping other machines' backups was turned off there (box backup serve turns it on)"
    else:
        mount, why = (pick or pick_drive)(bk, cfg, need, run)
        if not mount:
            return 0, "", "; ".join(why) or "it has no second drive"
        d = os.path.join(mount, FOLDER, "machines")
    used = bk.folder_bytes(d)
    free, total = free_total(d)
    limit = bk.serve_max_bytes(d if os.path.exists(d) else os.path.dirname(os.path.dirname(d)), cfg,
                               dict(bk.serve_state()))
    promised = 0
    for name, rec in bk.machines().items():
        if name != frm and rec.get("allowed") and rec.get("need") and not bk.snapshot_ids(rec["repo"]):
            promised += max(0, rec["need"] - bk.folder_bytes(rec["repo"]))
    own, st = bk.config(cfg)["repo"], bk.load()
    beside = 0
    if own.startswith("/") and first_backup(st, own) and not bk.same_drive_as_system(own):
        beside = int(st.get("need") or 0)
    available = free - margin(total) - beside
    room = max(0, min(available, limit - used) - promised)
    limited = limit - used < available and (room <= 0 or room < need)
    return room, d, LIMIT_REASON if limited else ""


def take_machine(bk, cfg, frm, need, run=subprocess.run, pick=None):
    """Keep `frm`'s backups from now on (`box backup serve` and `allow`); returns its key. Only with BACKUP_AUTO=on
    here too, and never a machine the owner denied."""
    if not on(cfg):
        raise ValueError("automatic backups are off there")
    room, d, why = room_here(bk, cfg, frm, need, run, pick)
    rec = bk.machines().get(frm)
    if not (rec and bk.snapshot_ids(rec["repo"])) and (why or room < need):
        raise ValueError(why or f"{gb(room)} to use there, and up to {gb(need)} is needed")
    if not bk.serve_dir(cfg):
        make_folder(os.path.dirname(os.path.dirname(d)))
        bk.check_serve_dir(d)
        bk.check_takeover(d)
        sb.set_config({"BACKUP_SERVE_DIR": d})
        try:
            bk.serve_apply(run)
        except (ValueError, OSError, subprocess.SubprocessError):
            sb.set_config({"BACKUP_SERVE_DIR": ""})
            raise
        sb.log_event("backup_serve_on", "treehouse", dir=d)
        rec = bk.machines().get(frm)
    if rec and not rec.get("allowed") and not rec.get("left"):
        raise ValueError("it was told not to take this machine's backups (box backup allow there)")
    if not rec or not rec.get("allowed"):
        bk.serve_allow(frm, run)
        path = os.path.join(bk.SERVE_ETC, f"{frm}.json")
        bk.write_secret_json(path, dict(bk.read_secret_json(path), need=need))
    return bk.serve_key(frm)


# ---------- the password of a backup on this machine's own second drive ----------
# The drive alone can't be read without it, and the machine's system drive holds the only copy: if that drive dies,
# the backup next to it is lost too. So every linked machine gets a copy (root only, never in its own backups).

def pass_id(bk):
    """Changes when the password does. Not a hash of it: the state file is readable by everyone."""
    return os.stat(bk.PASS_FILE).st_mtime_ns


def share_pass(bk, cfg, st, repo, now, ask=None):
    """Give the password to every linked machine that hasn't got it: hourly until one has, then daily."""
    ask = ask or ask_peer
    pid, me = pass_id(bk), bk.this_machine()
    others = [p for p in sb.boxes(cfg) if p != me]
    p = st.get("pass") if (st.get("pass") or {}).get("id") == pid else {"id": pid, "since": int(now)}
    on_ = [m for m in p.get("on") or [] if m in others]
    left = [m for m in others if m not in on_]
    if left and now - float(p.get("tried") or 0) > (86000 if on_ else 3000):
        p["tried"] = int(now)
        with open(bk.PASS_FILE) as f:
            text = json.dumps({"password": f.read().strip(), "repo": repo})
        for m in left:
            try:
                r = ask(cfg, m, "cert")
                if r.get("cert") and ask(cfg, m, "keep-pass", sealed=seal(r["cert"], text)).get("kept"):
                    on_.append(m)
            except (ValueError, OSError, subprocess.SubprocessError) as e:
                print(f"backup password to {m}: {e}", file=sys.stderr)
    # nobody to keep it: the owner is told, once (dashboard, box backup), until they have looked at it
    p.update(on=on_, alone=not on_ and (not others or now - p["since"] > 3 * 86400))
    st["pass"] = p


def pass_untold(st):
    p = st.get("pass") or {}
    return bool(p.get("alone")) and not p.get("shown")


def show_pass(bk, by):
    """The owner dashboard: the password, to keep somewhere else."""
    if bk.repo_kind(bk.config()["repo"]) not in ("local", "sftp") or not os.path.exists(bk.PASS_FILE):
        raise ValueError("this machine has no backup drive with a password of its own")
    with open(bk.PASS_FILE) as f:
        password = f.read().strip()
    st = bk.load()
    st["pass"] = dict(st.get("pass") or {"id": pass_id(bk)}, shown=int(time.time()))
    bk.save(st)
    sb.log_event("backup_password_shown", by)
    return password


def kept_passes(bk, name):
    return (bk.read_secret_json(os.path.join(KEPT_ETC, f"{name}.json")).get("passwords") or []) \
        if bk.NAME_RE.fullmatch(name) else []


def keep_pass(bk, frm, d):
    pw, repo = str(d.get("password") or ""), str(d.get("repo") or "")
    if not bk.NAME_RE.fullmatch(frm) or not 8 <= len(pw) <= 500 or not repo or len(repo) > 300:
        raise ValueError("that isn't a backup password")
    old = [x for x in kept_passes(bk, frm) if x.get("password") != pw]   # an older drive may still need an older one
    bk.write_secret_json(os.path.join(KEPT_ETC, f"{frm}.json"),
                         {"passwords": [{"password": pw, "repo": repo, "ts": int(time.time())}, *old][:5]})
    sb.log_event("backup_password_kept", None, machine=frm)


def fetch_pass(bk, cfg, repo, ask, run):
    """This machine was installed again and the drive's password went with the old system: ask for it back."""
    for peer in sb.boxes(cfg):
        if peer == bk.this_machine():
            continue
        with own_seal() as s:
            r = ask(cfg, peer, "give-pass", cert=s.cert)
            for x in json.loads(s.open(r["sealed"])) if r.get("sealed") else []:
                if opens(bk, repo, run, x["password"]):
                    fd = os.open(bk.PASS_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w") as f:
                        f.write(x["password"] + "\n")
                    return True
    return False


# ---------- T3's databases ----------

def site_copy(cfg, owner):
    """Separate slot for the T3 the public site opens after a move. '@' cannot occur in a treehouse account."""
    home = sb.owner_site_t3(cfg)[1]
    if home and owner and os.path.realpath(owner.pw_dir) != os.path.realpath(home):
        return owner.pw_name + "@site", home
    return None


def t3_sources(cfg):
    for name in sorted(sb.limited_accounts(cfg)):
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        yield name, pw, os.path.join(pw.pw_dir, T3_DB)
    owner = sb.owner_account(cfg)
    extra = site_copy(cfg, owner)
    if extra:
        name, home = extra
        if os.path.realpath(home) != home or not os.path.isdir(home) or os.stat(home).st_uid != owner.pw_uid:
            raise ValueError("OWNER_SITE_T3 must name a folder belonging to the owner")
        yield name, owner, os.path.join(home, T3_DB)


def copy_t3(cfg, run=subprocess.run):
    """Copy each T3 as its account, including a moved site. Exclude live files only after a successful copy."""
    os.makedirs(T3_COPIES, mode=0o711, exist_ok=True)
    os.chmod(T3_COPIES, 0o711)
    names, out = set(), []
    for name, pw, db in t3_sources(cfg):
        names.add(name)   # a history that is gone keeps its last copy: it may be the only one
        if not os.path.exists(db):
            continue
        d = os.path.join(T3_COPIES, name)
        if not os.path.isdir(d):
            os.mkdir(d, 0o700)
            os.chown(d, pw.pw_uid, pw.pw_gid)
        as_them = [] if pw.pw_uid == os.geteuid() else [
            "setpriv", "--reuid", str(pw.pw_uid), "--regid", str(pw.pw_gid), "--clear-groups", "--no-new-privs", "--"]
        r = run([*as_them, sys.executable, "-I", os.path.abspath(__file__), "copy-db", db,
                 os.path.join(d, os.path.basename(T3_DB))], capture_output=True, text=True, cwd="/", timeout=3600)
        if r.returncode == 0:
            out += [db, db + "-wal", db + "-shm"]
        else:
            print(f"T3's database of {name} is backed up as it lies: {(r.stderr or '').strip()[-200:]}", file=sys.stderr)
    for gone in set(os.listdir(T3_COPIES)) - names:
        shutil.rmtree(os.path.join(T3_COPIES, gone), ignore_errors=True)
    return out


def _yield_on_stalls():
    # Some NVMe schedulers ignore ionice. Leave gaps for foreground reads on
    # busy drives, with at most a minute of deliberate pauses per database.
    left = 1500
    def step():
        nonlocal left
        if left and sb.read_psi("io", include_recent=True).get("full", 0) >= 25:
            left -= 1
            time.sleep(0.04)
    return step


def copy_db(src, dst):
    """As the account: src's content into dst with SQLite's online backup; nothing to do when src hasn't changed."""
    def changed(p):
        try:
            return os.stat(p).st_mtime
        except OSError:
            return 0
    if changed(dst) > max(changed(src), changed(src + "-wal")):
        return 0
    if sbt3guard.threads(src) == 0 and (sbt3guard.threads(dst) or 0) >= sbt3guard.MIN_THREADS:
        print("it has no threads any more; the copy that has them stays", file=sys.stderr)
        return 1
    size = sum(os.path.getsize(p) for p in (src, src + "-wal") if os.path.exists(p))
    free, total = free_total(os.path.dirname(dst))
    if free - size < margin(total) // 2:
        print("too little room on the drive for a copy", file=sys.stderr)
        return 1
    tmp = dst + ".tmp"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    began = time.time()
    a = sqlite3.connect(f"file:{urllib.parse.quote(src)}?mode=ro", uri=True, timeout=30)
    b = sqlite3.connect(tmp)
    try:
        if a.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            a.backup(b)
        else:
            # Pin one read snapshot across backup steps. Without this, writes from
            # an active chat can restart a stepped backup indefinitely. Never
            # pause a rollback-journal reader that would block the writer.
            a.execute("BEGIN")
            a.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            pages = max(1, (4 << 20) // a.execute("PRAGMA page_size").fetchone()[0])
            yield_io = _yield_on_stalls()
            def progress(status, remaining, total):
                if status == sqlite3.SQLITE_OK and remaining:
                    yield_io()
            a.backup(b, pages=pages, progress=progress)
    finally:
        b.close()
        a.close()
    os.chmod(tmp, 0o600)
    os.utime(tmp, (began, began))   # what is written while it copies counts as newer
    os.replace(tmp, dst)
    return 0


# ---------- the weekly test restore ----------

class Untested(Exception):
    """The test couldn't be made (the other machine is off, no room here): says nothing about the backups."""


def test_due(st, repo, now):
    t = st.get("test") or {}
    if t.get("repo") != repo:
        return True
    if t.get("ok") is False:
        return now - t["ts"] > TEST_AGAIN - 1800
    return now - float(t.get("good") or 0) > TEST_EVERY - 1800


def sha(path):
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a file")
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def unchanged(bk, node):
    """The live file is still the one the snapshot has: same size, and written and changed at the same times."""
    try:
        st = os.lstat(node["path"])
    except OSError:
        return False
    times = [(bk.parse_time(node.get(k)), getattr(st, f"st_{k}")) for k in ("mtime", "ctime")]
    return stat.S_ISREG(st.st_mode) and st.st_size == node.get("size") and all(
        a is not None and abs(a - b) < 1e-4 for a, b in times)


def choose(bk, lines, owner="", rng=random):
    """(up to TEST_FILES files picked at random, T3's database copy or None) from `restic ls --json`. Read line by
    line: a listing of a million files never sits in memory."""
    pool, seen, dbs = [], 0, []
    for ln in lines:
        try:
            n = json.loads(ln)
        except ValueError:
            continue
        p = n.get("path") or ""
        if n.get("type") != "file" or not n.get("size") or re.search(r"[*?\[\]\\\n\r]", p) or p != p.strip():
            continue
        if p.startswith(T3_COPIES + "/"):
            if p.endswith("/" + os.path.basename(T3_DB)):
                dbs.append(n)
        elif n["size"] <= TEST_FILE_MAX:
            seen += 1
            if len(pool) < 40 * TEST_FILES:
                pool.append(n)
            elif (i := rng.randrange(seen)) < len(pool):
                pool[i] = n
    rng.shuffle(pool)
    files, total = [], 0
    for n in pool:
        if len(files) < TEST_FILES and total + n["size"] <= TEST_TOTAL_MAX and unchanged(bk, n):
            files.append(n)
            total += n["size"]
    dbs = [n for n in dbs if unchanged(bk, n)]
    dbs.sort(key=lambda n: (os.path.basename(os.path.dirname(n["path"])) != owner, n["size"]))
    return files, (dbs[0] if dbs else None)


def restore_and_compare(bk, restic, env, host, owner, run, popen):
    """One snapshot, restored in part and compared. Returns (files, T3 included?); raises ValueError when the backup
    is not what it should be, Untested when there was nothing to go by."""
    r = run([restic, "snapshots", "--json", "--latest", "1", "--host", host, "--no-lock"], env=env,
            capture_output=True, text=True, timeout=1800)
    if r.returncode:
        raise ValueError(f"the snapshots can't be listed: {bk.scrub(r.stderr, env).strip()[-200:]}")
    snaps = [s for s in json.loads(r.stdout or "[]") if bk.parse_time(s.get("time"))]
    if not snaps:
        raise Untested("there is no snapshot of this machine yet")
    snap = max(snaps, key=lambda s: bk.parse_time(s["time"]))["id"]
    with tempfile.TemporaryFile("w+") as err:
        p = popen([restic, "ls", "--json", "--no-lock", snap], env=env, stdout=subprocess.PIPE, stderr=err, text=True)
        with p.stdout:
            files, db = choose(bk, p.stdout, owner)
        if p.wait():
            err.seek(0)
            raise ValueError(f"the newest snapshot can't be listed: {bk.scrub(err.read(), env).strip()[-200:]}")
    want = files + ([db] if db else [])
    if not want:
        raise Untested("every file has changed since the last backup")
    shutil.rmtree(TEST_DIR, ignore_errors=True)   # from a test the machine was switched off in
    os.makedirs(TEST_DIR, mode=0o700)
    try:
        free, total = free_total(TEST_DIR)
        if free - sum(n["size"] for n in want) < margin(total) // 2:
            raise Untested("too little room on this machine's own drive to restore into")
        with tempfile.NamedTemporaryFile("w", prefix="sb-backup-incl-") as f:
            f.write("".join(n["path"] + "\n" for n in want))
            f.flush()
            # --no-cache: what is tested is what lies there, not this machine's own copies of its index
            r = run([restic, "restore", snap, "--target", TEST_DIR, "--include-file", f.name, "--no-lock", "--no-cache",
                     "--quiet"], env=env, capture_output=True, text=True, timeout=6 * 3600)
        if r.returncode:
            raise ValueError(f"restoring failed: {bk.scrub(r.stderr, env).strip()[-200:]}")
        for n in want:
            back = TEST_DIR + n["path"]
            try:
                same = sha(back) == sha(n["path"])
            except OSError:
                same = False
            if not same and unchanged(bk, n):
                raise ValueError(f"{n['path']} came back different from the file it was made of")
        if db and os.path.basename(os.path.dirname(db["path"])) == owner:
            check_db(TEST_DIR + db["path"])
        return len(files), bool(db)
    finally:
        shutil.rmtree(TEST_DIR, ignore_errors=True)


def check_db(path):
    """The owner account's restored T3 database opens and is whole (friends' are only compared: root opens no file of theirs)."""
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(path)}?immutable=1", uri=True)
        try:
            got = con.execute("PRAGMA quick_check(1)").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        got = str(e)
    if got != "ok":
        raise ValueError(f"T3's restored database is damaged: {got[:150]}")


def restore_test(bk, cfg, st, repo, env, now, run=subprocess.run, popen=subprocess.Popen, host=""):
    """Test the newest snapshot and note the result in st["test"]: {repo, ts, ok, files, t3, good, error | skipped}."""
    old = st.get("test") if (st.get("test") or {}).get("repo") == repo else {}
    t = {"repo": repo, "ts": int(now), **({"good": old["good"]} if old.get("good") else {})}
    owner = sb.owner_account(cfg)
    site = site_copy(cfg, owner)
    check_owner = site[0] if site else (owner.pw_name if owner else "")
    m = bk.REST_URL_RE.fullmatch(repo)
    try:
        try:
            t["files"], t["t3"] = restore_and_compare(bk, bk.ensure_restic(run), env, host or bk.socket.gethostname(),
                                                      check_owner, run, popen)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            if m and not bk.reachable(m["ip"], m["port"]):
                raise Untested(f"{bk.where(repo, cfg)} stopped answering") from e
            raise
        t.update(ok=True, good=int(now))
    except Untested as e:
        t = dict(old, repo=repo, skipped=str(e))
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        t.update(ok=False, error=str(e)[:400])
        if old.get("ok") is not False:
            sb.log_event("backup_test_failed", None, why=t["error"])
    st["test"] = t
    return t


# ---------- `box backup auto on|off` ----------

def switch(bk, turn_on, by, run=subprocess.run):
    """What to tell the person."""
    sb.set_config({"BACKUP_AUTO": "on" if turn_on else "off"})
    sb.log_event("backup_auto_on" if turn_on else "backup_auto_off", by)
    c, st = bk.config(), bk.load()
    if turn_on:
        bk._enable(run, ["sharedbox-backup.timer"], now=True)
        run(["systemctl", "start", "--no-block", "sharedbox-backup.service"], capture_output=True)
        if c["repo"]:
            return f"Automatic backups are on. They keep going to {bk.where(c['repo'])}, now with a test restore every week."
        return ("Automatic backups are on. This machine is looking for a second drive, here or on a linked machine that "
                "has them on too, and starts the first backup by itself: box backup shows where, or why it is waiting.")
    kept = ""
    if c["repo"] and (st.get("auto") or {}).get("repo") == c["repo"]:
        sb.set_config({"BACKUP_DIR": ""})
        bk._disable(run, ["sharedbox-backup.timer"], now=True)
        kept = f" The backups made so far stay at {bk.where(c['repo'])}."
    elif c["repo"]:
        kept = f" The backups set up by hand go on, to {bk.where(c['repo'])}."
    else:
        bk._disable(run, ["sharedbox-backup.timer"], now=True)
    if bk.serve_dir():
        kept += " Machines that already keep their backups here go on doing so (box backup serve off stops that)."
    return "Automatic backups are off." + kept


def set_every(bk, hours, at, by):
    """`box backup every HOURS [--at HOUR]`: how often this machine backs up. at None = the start hour stays."""
    if hours not in sb.BACKUP_EVERY or isinstance(hours, bool):
        raise ValueError("backups can run every " + ", ".join(map(str, sb.BACKUP_EVERY[:-1]))
                         + f" or {sb.BACKUP_EVERY[-1]} hours")
    if at is not None and (isinstance(at, bool) or at not in range(24)):
        raise ValueError("the start hour is a number from 0 to 23")
    sb.set_config({"BACKUP_EVERY_HOURS": str(hours), **({"BACKUP_START_HOUR": str(at)} if at is not None else {})})
    cfg = sb.load_config(sb.CONF_PATH)
    often = sb.backup_often(cfg)
    sb.log_event("backup_every", by, often=often)
    return (f"Backups now run {often}." if bk.config(cfg)["repo"] else
            f"Backups will run {often} once they have a place to go (box backup says more).")


def set_every_all(bk, hours, at, by, ask=None):
    """The same on every linked machine, this one first: a wrong number then changes nothing anywhere."""
    me = bk.this_machine()
    out = [f"{me}: {set_every(bk, hours, at, by)}"]
    cfg = sb.load_config(sb.CONF_PATH)
    for peer in sb.boxes(cfg):
        if peer != me:
            r = (ask or ask_peer)(cfg, peer, "every", hours=hours, at=at)
            out.append(f"{peer}: {r.get('message') or r.get('error') or 'no answer'}")
    return "\n".join(out)


def set_keep(bk, what, by):
    """`box backup keep newest|history`: for this machine's own repository and the ones it keeps for others."""
    if what not in ("newest", "history"):
        raise ValueError("keep newest (one backup of each machine) or history (days, weeks and months)")
    sb.set_config({"BACKUP_KEEP": what})
    sb.log_event("backup_keep", by, what=what)
    return ("Only the newest backup is kept; older ones go at the next daily cleanup, and can't be brought back." if what == "newest" else
            "Older backups are kept again from now on: days, weeks and months.")


def set_keep_all(bk, what, by, ask=None):
    me = bk.this_machine()
    out = [f"{me}: {set_keep(bk, what, by)}"]
    cfg = sb.load_config(sb.CONF_PATH)
    for peer in sb.boxes(cfg):
        if peer != me:
            r = (ask or ask_peer)(cfg, peer, "keep", what=what)
            out.append(f"{peer}: {r.get('message') or r.get('error') or 'no answer'}")
    return "\n".join(out)


def switch_all(bk, turn_on, by, run=subprocess.run, ask=None):
    """The same on every linked machine, this one last: it can then use one that was just turned on. A machine that
    finds no place yet looks again within the hour."""
    cfg, me = sb.load_config(sb.CONF_PATH), bk.this_machine()
    out = []
    for peer in sb.boxes(cfg):
        if peer != me:
            r = (ask or ask_peer)(cfg, peer, "auto", on=turn_on)
            out.append(f"{peer}: {r.get('message') or r.get('error') or 'no answer'}")
    return "\n".join([*out, f"{me}: {switch(bk, turn_on, by, run)}"])


if __name__ == "__main__":   # copy_t3, as each account
    if len(sys.argv) != 4 or sys.argv[1] != "copy-db":
        sys.exit("usage: sbbackupauto.py copy-db SRC DST")
    try:
        sys.exit(copy_db(sys.argv[2], sys.argv[3]))
    except (OSError, sqlite3.Error) as e:
        sys.exit(str(e))
