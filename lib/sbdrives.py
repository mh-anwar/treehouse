"""The machine's drives: what each one is, how it is doing, and good use for the ones besides the system's.

Root's part (`sharedbox-janitor drives`, a service of its own, hourly) looks at every drive (`look`), writes what it found
for `box drives` (STATE), and picks a place for idle files (`choose`). Each account's part (`box _drives-pass`, `idle_pass`)
then moves its own big idle folders out of /tmp to that place and leaves a link, so their paths go on working.

Why idle files and not /tmp itself: a second drive is often an old one. A drive can stop answering while it is in use, and
whatever touches it then waits for good. What agents work in stays on the system's drive; only folders nobody has used for
IDLE_HOURS go, so such a drive holds up nobody but the one who opens an old folder.

Rules:
  - Nothing is ever formatted, and no filesystem is mounted here. A drive without a usable filesystem is only shown.
  - A drive is used when it is built in, mounted at every start, not the one the files are on, healthy, and passed `probe`
    (write, read back, compare). One that stops answering is left alone until the next start of the machine.
  - The first touch of a drive is always in a process of its own, which is left behind when it hangs.
  - Only copies of things in /tmp go there. A folder is swapped for its link only if nothing in it changed while it was copied.
  - `mv` and `cp -r` of a link take the link, not the files. So before a copy without its link in /tmp goes, the account's
    home is searched for links to it; the files are then brought to where the link is.

Stdlib only; paths and measurements are parameters, so it's unit-testable.
"""

import contextlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time

import sbclean

STATE_DIR = os.environ.get("SHAREDBOX_STATE", "/var/lib/sharedbox")
STATE = os.path.join(STATE_DIR, "drives.json")   # world-readable: no serial numbers in it
FOLDER = sbclean.IDLE_FOLDER        # at the top of the chosen drive, root's: <uid>/<name>-<6 hex>, each account's own
FAST, SLOW = ("NVMe", "SSD"), ("hard disk",)

GB = 1 << 30
DAY = 86400
IDLE_HOURS = 6                      # a folder nobody read or changed for this long is idle
WORTH_MOVING = 100 << 20            # smaller ones stay: many links for little room
MOVE_BELOW_PCT = 40                 # with more of the system's disk free, moving gains nothing
KEEP_DAYS = 14                      # how long an idle folder stays on the other drive while that has room
BACKUP_SHARE = 0.25                 # of the free room on a drive that also keeps backups: they come first
PASS_S = 40 * 60                    # no new folder is started after this
PROBE_S = 90                        # a busy hard disk takes seconds for the probe; one that hangs, for ever
PROBE_BYTES = 4 << 20
WORN_PCT = 90
PART, MOVING = ".partial-", ".treehouse-moving-"
IDLE_TAG = "user.treehouse.idle"


def enabled(cfg, point):
    return (str(cfg.get("SPARE_DRIVES") or "auto").strip().lower() == "auto"
            and point not in str(cfg.get("SPARE_DRIVES_SKIP") or "").split())


def idle_tag(path, name):
    """Bind the cleanup label to this directory. Copying a tree with cp -a must not authorize its deletion."""
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ValueError("unexpected idle folder")
    return os.fsencode(f"v1:{st.st_uid}:{st.st_ino}:{name}")


def managed(path):
    try:
        name = os.path.basename(path).removeprefix(PART)
        return os.getxattr(path, IDLE_TAG, follow_symlinks=False) == idle_tag(path, name)
    except (OSError, ValueError):
        return False


# ---------- commands that may never come back ----------

def ask(cmd, timeout, data=None):
    """(exit code, output) of a command, or (None, "") when it didn't end in time. It is told to stop but not waited for: a
    program that waits for a dead drive can't be stopped, and subprocess.run would wait with it."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE if data else subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    except OSError:
        return 127, ""
    try:
        out, _ = p.communicate(data, timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        p.kill()
        return None, ""


# ---------- what the drives are ----------

def smart_verdict(text, before=None):
    """({counts}, [what is wrong with it]) from `smartctl -H -A`. before: the counts of the last look. A count of cable errors
    says something about today only when it grows: it is never reset, not even by a better cable."""
    n, why = {}, []
    h = re.search(r"(?:overall-health self-assessment test result|SMART Health Status):\s*(\S+)", text or "")
    if h and h[1] not in ("PASSED", "OK"):
        why.append("it says itself that it is failing")
    for key, pat in (("reallocated", r"^\s*5 \S+.*\s(\d+)(?: \(.*\))?$"), ("pending", r"^\s*197 \S+.*\s(\d+)(?: \(.*\))?$"),
                     ("uncorrectable", r"^\s*198 \S+.*\s(\d+)(?: \(.*\))?$"), ("cable", r"^\s*199 \S+.*\s(\d+)(?: \(.*\))?$"),
                     ("media", r"Media and Data Integrity Errors:\s+([\d,]+)"), ("worn", r"Percentage Used:\s+(\d+)%")):
        m = re.search(pat, text or "", re.M)
        if m:
            n[key] = int(m[1].replace(",", ""))
    if n.get("reallocated") or n.get("pending") or n.get("uncorrectable") or n.get("media"):
        why.append("it has damaged spots")
    if n.get("worn", 0) >= WORN_PCT:
        why.append("it is worn out")
    if before and "cable" in before and n.get("cable", 0) > before["cable"]:
        why.append("its connection has new errors (often the cable)")
    return n, why


def kind_of(d):
    tran = str(d.get("tran") or "").lower()
    if tran == "usb":
        return "USB drive"
    if tran == "nvme" or str(d.get("name")).startswith("nvme"):
        return "NVMe"
    return "hard disk" if d.get("rota") in (True, 1, "1") else "SSD"


def yes(v):
    return v in (True, 1, "1")


def inventory(tree):
    """[{name, model, kind, size, removable, parts: [{path, fstype, size, uuid, mounts}]}] of the real drives in
    `lsblk -J -b -o NAME,PATH,TYPE,SIZE,MODEL,TRAN,ROTA,RM,HOTPLUG,FSTYPE,UUID,MOUNTPOINTS`."""
    out = []
    for d in tree.get("blockdevices") or []:
        name = str(d.get("name") or "")
        if d.get("type") != "disk" or not d.get("size") or name.startswith(("loop", "zram", "ram", "sr", "fd", "nbd")):
            continue
        parts = []

        def walk(row, into=parts):
            kids = row.get("children") or []
            if row.get("fstype") or not kids:
                into.append({"path": row.get("path"), "fstype": row.get("fstype") or "", "size": int(row.get("size") or 0),
                             "uuid": row.get("uuid") or "", "mounts": [m for m in row.get("mountpoints") or [] if m]})
            for c in kids:
                walk(c, into)
        walk(d)
        out.append({"name": name, "model": " ".join(str(d.get("model") or "").split())[:80], "kind": kind_of(d),
                    "size": int(d["size"]), "parts": parts,
                    "removable": yes(d.get("rm")) or yes(d.get("hotplug")) or str(d.get("tran")).lower() == "usb"})
    return out


# ---------- does it answer ----------

PROBE = """
import os, sys
d, n = sys.argv[1], int(sys.argv[2])
v = os.statvfs(d)
p = os.path.join(d, ".probe-%d" % os.getpid())
data = os.urandom(n)
fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
try:
    os.write(fd, data); os.fsync(fd)
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    same = os.pread(fd, n, 0) == data
finally:
    os.close(fd); os.unlink(p)
print("ok" if same else "differs", v.f_bavail * v.f_frsize, v.f_blocks * v.f_frsize)
"""


def probe(folder, timeout=PROBE_S, size=PROBE_BYTES):
    """("ok"|"differs"|"error"|"hangs", free, total): writes a small file, reads it back from the drive, compares."""
    code, out = ask([sys.executable, "-I", "-c", PROBE, folder, str(size)], timeout)
    if code is None:
        return "hangs", 0, 0
    w = out.split()
    return (w[0], int(w[1]), int(w[2])) if code == 0 and len(w) == 3 else ("error", 0, 0)


# ---------- which one to use ----------

def room_for_idle(free, total, held, backups, margin):
    """Bytes idle folders may still take on a drive, given what they hold already. Never its last tenth; next to backups only
    a share of what is free, so that the backups can grow."""
    room = free - margin(total)
    if backups:
        room = min(room, int((free + held) * BACKUP_SHARE) - held)
    return max(0, room)


def has_backups(mount):
    """Does a backup repository (restic's layout) lie on this drive, at most three folders down? The settings name only the
    ones treehouse writes to now, not a second copy or one made by hand."""
    level = [mount]
    for _ in range(4):
        deeper = []
        for d in level:
            names = set(list_names(d))
            if {"config", "keys", "snapshots", "index"} <= names:
                return True
            deeper += [p for p in (os.path.join(d, n) for n in sorted(names)[:200]) if sbclean._is_real_dir(p)]
        level = deeper[:2000]
    return False


def choose(rows):
    """The place for idle files: of the drives that can take some, one without backups first, then the one with most room."""
    good = [r for r in rows if r.get("room", 0) >= WORTH_MOVING and not r.get("why")]
    return max(good, key=lambda r: (not r["backups"], r["room"], r["point"])) if good else None


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


# ---------- one account's idle folders (as that account) ----------

def plain(path):
    """Only folders, files and links, all this account's, on one filesystem: a socket, a pipe or a mounted folder in it, or
    something of another account, and it stays where it is."""
    me = os.getuid()
    try:
        top = os.lstat(path)
    except OSError:  # gone since the idle list was made (its owner cleaned up): nothing to move
        return False
    if not stat.S_ISDIR(top.st_mode) or top.st_uid != me:
        return False
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    st = e.stat(follow_symlinks=False)
                    if st.st_uid != me or st.st_dev != top.st_dev or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)
                                                                          or stat.S_ISLNK(st.st_mode)):
                        return False
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except OSError:
            return False
    return True


def copy(src, dst):
    """`cp -a` keeps times, modes, holes and hard links. True when all of it arrived."""
    r = subprocess.run(["cp", "-a", "--sparse=always", "--reflink=auto", "-T", "--", src, dst], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return r.returncode == 0


def swap(path, dst, new):
    """Put `new` (a link to dst, or the files brought back) at `path`, whatever is there now stepping aside first; it is put
    back when that fails. Returns where the old one is now."""
    aside = os.path.join(os.path.dirname(path), MOVING + secrets.token_hex(3) + "-" + os.path.basename(path))
    os.rename(path, aside)
    try:
        new(dst, path)
    except OSError:
        os.rename(aside, path)
        raise
    return aside


def move_out(path, dest, size, in_use):
    """One idle folder to the other drive, a link in its place. Bytes moved, 0 when it stayed (it was used meanwhile, or the
    copy failed). Until the swap nothing about the original changes."""
    start = time.time()
    dst = os.path.join(dest, os.path.basename(path)[:80] + "-" + secrets.token_hex(3))
    part = os.path.join(dest, PART + os.path.basename(dst))
    if os.path.lexists(dst):
        return 0
    try:
        os.mkdir(part, 0o700)
    except OSError:
        return 0
    try:
        # A missing label (including filesystems without xattrs) leaves the original in place.
        os.setxattr(part, IDLE_TAG, idle_tag(part, os.path.basename(dst)), follow_symlinks=False)
        if not copy(path, part) or not managed(part) or sbclean._changed_since(path, start) or sbclean._inside(path, in_use()):
            return 0
        os.rename(part, dst)
        try:
            aside = swap(path, dst, os.symlink)
        except OSError:
            sbclean._remove_tree(dst)
            return 0
    except (OSError, ValueError):
        return 0
    finally:
        if os.path.lexists(part):
            sbclean._remove_tree(part)
    sbclean._remove_tree(aside)
    return size


def tidy(folder):
    """Restore a stepped-aside folder only when the original path is empty. Never delete by prefix."""
    for n in list_names(folder):
        if not re.fullmatch(re.escape(MOVING) + r"[0-9a-f]{6}-.+", n):
            continue
        p, was = os.path.join(folder, n), os.path.join(folder, n[len(MOVING) + 7:])
        with contextlib.suppress(OSError):
            if os.lstat(p).st_uid != os.getuid():
                continue
            if not os.path.lexists(was):
                os.rename(p, was)


def list_names(folder):
    try:
        return sorted(os.listdir(folder))
    except OSError:
        return []


def links_to(dest, folder):
    """{copy: its link} for the links directly in `folder`."""
    out = {}
    for n in list_names(folder):
        p = os.path.join(folder, n)
        with contextlib.suppress(OSError):
            if os.path.islink(p) and os.lstat(p).st_uid == os.getuid() and os.path.dirname(os.readlink(p)) == dest:
                out[os.readlink(p)] = p
    return out


def links_in_home(dest, home, tmp=()):
    """{copy: [links]} anywhere in the home or this account's own folders in /tmp, or None when they couldn't be searched to
    the end (then nothing may go). Not in the Docker store: other ids own its files, and nobody moves a link there."""
    tops = [home]
    for t in tmp:
        for n in list_names(t):
            st = sbclean._lstat(os.path.join(t, n))
            if st and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
                tops.append(os.path.join(t, n))
    store = [os.path.join(home, ".local/share", n) for n in ("docker", "containers")]
    r = subprocess.run(["find", *tops, "-xdev", "(", "-path", store[0], "-o", "-path", store[1], ")", "-prune", "-o",
                        "-type", "l", "-lname", glob_quote(dest) + "/*", "-printf", "%p\\0%l\\0"],
                       stdin=subprocess.DEVNULL, capture_output=True, check=False)
    if r.returncode != 0:
        return None
    w = [os.fsdecode(x) for x in r.stdout.split(b"\0")[:-1]]
    out = {}
    for link, target in zip(w[::2], w[1::2]):
        out.setdefault("/".join([dest, target[len(dest) + 1:].split("/")[0]]), []).append((link, target))
    return out


def glob_quote(s):
    return re.sub(r"([\\*?\[\]])", r"\\\1", s)


def bring_back(src, links, size, free):
    """Somebody moved the link out of /tmp: they meant the files. Those go to where the link is, if there is room. True when
    every link has its own files and the copy on the other drive isn't needed any more."""
    for link, target in links:
        if target != src or free() < 2 * size + GB:   # a link to something inside it, or no room: the copy stays
            return False
        part = os.path.join(os.path.dirname(link), PART + secrets.token_hex(3))
        try:
            if not copy(src, part):
                return False
            os.unlink(swap(link, part, os.rename))
        except OSError:
            return False
        finally:
            if os.path.lexists(part):
                sbclean._remove_tree(part)
    return True


def idle_pass(plan, now=None, in_use=sbclean.my_paths, search=links_in_home, home=None):
    """plan: {dest, room, move, min_days, keep_days, tmp_dirs}. First what can go from the other drive, then what can come."""
    now, home, dest = now or time.time(), home or os.path.expanduser("~"), plan["dest"]
    tmp, end = plan.get("tmp_dirs", ["/tmp", "/var/tmp"]), time.monotonic() + PASS_S
    rep = {"moved": 0, "bytes": 0, "freed": 0, "back": 0}
    st = os.lstat(dest)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("the folder for idle files isn't this account's own")
    for t in tmp:
        tidy(t)
    linked = {}
    for t in tmp:
        linked.update(links_to(dest, t))
    used = in_use()
    room, want = plan["room"], plan.get("want", 0)
    # Room can only increase during expiry. No copy younger than this can go,
    # even if other copies are removed first.
    days = min(plan["min_days"], plan["keep_days"]) if room < want else plan["keep_days"]
    cutoff = now - days * DAY
    old = []
    for n in list_names(dest):
        p = os.path.join(dest, n)
        if not managed(p):
            continue
        if n.startswith(PART):   # a pass was cut off while it copied: passes of one account never overlap
            sbclean._remove_tree(p)
        elif not sbclean._inside(p, used):
            s = os.lstat(p)
            # when it came here counts as use: drives are often mounted without access times
            link = sbclean._lstat(linked[p]) if p in linked else None
            last = max(s.st_ctime, s.st_mtime, link.st_mtime if link else 0)
            if last >= cutoff:
                continue
            size, newest = sbclean._usage(p, keep_git=True, cutoff=cutoff, metadata=True)
            if size is not None:
                old.append((max(last, newest), p, size))
    wanted = None
    for last, p, size in sorted(old):
        age = (now - last) / DAY
        if age > plan["keep_days"] or (age > plan["min_days"] and room < want):
            if p not in linked:
                wanted = search(dest, home, tmp) if wanted is None else wanted
                if wanted is None:
                    break   # not searched to the end: nothing goes
                if p in wanted and not bring_back(p, wanted[p], size, lambda: shutil.disk_usage(home).free):
                    continue
                rep["back"] += p in wanted
            if not managed(p) or sbclean._inside(p, in_use()):
                continue
            if p in linked:
                os.unlink(linked[p])
            sbclean._remove_tree(p)
            room += size
            rep["freed"] += size
    if not plan.get("move") or room < WORTH_MOVING:
        return rep
    idle = []
    cutoff = now - IDLE_HOURS * 3600
    for t in tmp:
        for n in list_names(t):
            p = os.path.join(t, n)
            if n.startswith((*sbclean.TMP_SKIP_PREFIX, MOVING, f"claude-{os.getuid()}", ".")) or sbclean._inside(p, used):
                continue
            with contextlib.suppress(OSError):
                s = os.lstat(p)
                if stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and s.st_ctime < cutoff:
                    size, _ = sbclean._usage(p, keep_git=True, cutoff=cutoff, metadata=True)
                    # A recent metadata change can hide behind preserved timestamps.
                    if size is not None and WORTH_MOVING <= size <= room:
                        idle.append((size, p))
    for size, p in sorted(idle, reverse=True):
        if room < WORTH_MOVING or time.monotonic() > end:
            break
        if size > room or not plain(p):
            continue
        n = move_out(p, dest, size, in_use)
        if n:
            room -= n
            rep["moved"] += 1
            rep["bytes"] += n
    return rep


# ---------- for people ----------

def size_text(n):
    return f"{n / (1 << 40):.1f} TB" if n >= 1 << 40 else f"{n / (1 << 30):.0f} GB" if n >= 1 << 30 else f"{n >> 20} MB"


def lines(state):
    """What `box drives` prints: every drive, what it is used for, and why not when it isn't."""
    out = []
    for d in state.get("drives") or []:
        out.append(f"{d['model'] or d['name']}: {d['kind']}, {size_text(d['size'])}. {d['use']}")
        out += ["  " + w[:1].upper() + w[1:] + "." for w in d.get("why") or []]
        for p in d.get("places") or []:
            out.append(f"  {p['point']}: {size_text(p['free'])} free of {size_text(p['total'])}"
                       + (f", {size_text(p['held'])} of it in idle temporary files" if p.get("held") else ""))
    return out or ["The drives haven't been looked at yet. That happens within an hour of starting."]


def dump(state):
    return json.dumps(state, indent=1)
