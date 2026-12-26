"""The disk reserve: a file that holds a few GB back, so a full disk isn't the end of everyone's T3.

What a full disk does: a T3 that runs stays up, but can't save a message; one that starts (the nightly restart, waking
from its sleep) exits, because it writes its settings first. Databases stop, sign-ins and servers fail in odd ways. All
of that is over the moment there is room again.

So the disk never gets completely full: `run` (root, first thing in the health sample, every minute) keeps a file of
size_for() on the disk with the system and on the one with the homes (usually the same one). When less than half its size is left it deletes
the file, which takes milliseconds and needs no room. sharedbox-disk-freed.service then finds out what grew (`grew`), opens
a problem that names it, and runs treehouse's normal cleanups. The file is made again once three times its size has been
free for ROOM_S.

It is space, not a limit: a program that writes without end fills the reserve too, only later.

A file and not ext4's own reserved blocks (5% that only root may use): containers and services that run as root fill
those as well, and other filesystems have none. It holds real blocks (fallocate), so making it writes almost nothing.

Stdlib only; paths and measurements are parameters, so it's unit-testable.
"""

import os
import re
import stat
import subprocess
import time

STATE_DIR = os.environ.get("SHAREDBOX_STATE", "/var/lib/sharedbox")
STATE = os.path.join(STATE_DIR, "disk-reserve.json")   # {mount point: {"state", "bytes", "freed"?, "room_since"?}}
GREW = os.path.join(STATE_DIR, "disk-grew.json")       # {mount point: {"ts", "grew": [[bytes, what]]}}, written later
UNIT = "sharedbox-disk-freed.service"
# (folder whose disk is meant, the file). Only root can write in these folders, so nobody else can put a file there.
PLACES = (("/var/lib/treehouse", "/var/lib/treehouse/disk-reserve"), ("/home", "/home/.treehouse-disk-reserve"))
FILESYSTEMS = ("ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs")   # where a preallocated file really holds its blocks

GB = 1 << 30
SHARE, LEAST, MOST = 0.02, GB // 4, 4 * GB   # auto: 2% of the disk, within these
SMALLEST_DISK = 8 * GB                       # a smaller one has no room to give away
ROOM_S = 600                                 # room must last this long before the reserve takes some of it again
GREW_S = 86400                               # "what grew" looks this far back
WORTH_SAYING = 100 << 20
SUFFIX = {"": GB, "G": GB, "GB": GB, "M": 1 << 20, "MB": 1 << 20}


def size_for(setting, total):
    """Bytes to hold back on a disk of `total` bytes. setting: auto, off, or a size (8G, 500M); never over a tenth."""
    s = str(setting if setting is not None else "auto").strip().upper()
    if s in ("", "AUTO", "ON", "YES", "TRUE"):
        return 0 if total < SMALLEST_DISK else int(min(MOST, max(LEAST, total * SHARE)))
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([GM]?B?)", s)
    if not m or m[2] == "B":
        return 0
    return int(min(float(m[1]) * SUFFIX[m[2]], total / 10))


def free_total(path):
    """(bytes ordinary accounts can still use, bytes in all)."""
    v = os.statvfs(path)
    return v.f_bavail * v.f_frsize, v.f_blocks * v.f_frsize


def held(path):
    """Bytes the reserve file holds; 0 when there is none. Anything but root's own plain file there isn't ours: None."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
        return None
    return st.st_blocks * 512


def mounts(text):
    """[(mount point, filesystem, source, major:minor, options)] from /proc/self/mountinfo, in the order mounted."""
    out = []
    for line in text.splitlines():
        a, _, b = line.partition(" - ")
        a, b = a.split(), b.split()
        if len(a) >= 6 and len(b) >= 2:
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), a[4])
            out.append((point, b[0], b[1], a[2], a[5].split(",")))
    return out


def mount_of(path, table):
    """The entry of `mounts` a path lies on: the longest mount point above it, the last one mounted there."""
    best = None
    for m in table:
        if (path == m[0] or path.startswith(m[0].rstrip("/") + "/")) and (best is None or len(m[0]) >= len(best[0])):
            best = m
    return best


def places(table, where=PLACES, dev=lambda p: os.stat(p).st_dev):
    """[(mount point, folder, file)]: one per disk, whatever folders it is mounted on."""
    out, seen = [], set()
    for folder, path in where:
        try:
            d = dev(folder)
        except OSError:
            continue
        m = mount_of(folder, table)
        if d in seen or not m or m[1] not in FILESYSTEMS or "ro" in m[4]:
            continue
        seen.add(d)
        out.append((m[0], folder, path))
    return out


def low(size):
    return size // 2


def decide(free, size, have, room_since, now):
    """(what to do, since when there has been room). free: what is left now; size: what the reserve should be; have:
    what it holds. "free": nearly nothing left, let go. "drop": it is switched off. "make": there is room for it."""
    if not size:
        return ("drop" if have else ""), 0
    if have and free < low(size):
        return "free", 0
    if have and 0.9 * size <= have <= 1.1 * size:
        return "", 0
    if free + have < 3 * size:
        return "", 0
    since = room_since or now
    return ("make" if now - since >= ROOM_S else ""), since


def make(path, size):
    """The file with its blocks. False, and nothing left behind, when this filesystem doesn't give them."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.posix_fallocate(fd, 0, size)
        ok = os.fstat(fd).st_blocks * 512 >= 0.9 * size
    except OSError:
        ok = False
    finally:
        os.close(fd)
    if not ok:
        os.unlink(path)
    return ok


def step(folder, path, setting, old, now, space=free_total):
    """One disk, one minute: its new record. "state": kept, freed (let go, not made again yet), none (no room for it so
    far, or this disk is too small), off, or foreign (something else has its name)."""
    free, total = space(folder)
    size, have = size_for(setting, total), held(path)
    if have is None:
        return {"state": "foreign", "bytes": 0}
    act, since = decide(free, size, have, float(old.get("room_since") or 0), now)
    if act == "free":
        os.unlink(path)
        after = space(folder)[0]
        return {"state": "freed", "bytes": 0, "gave": max(0, after - free), "freed": int(now), "left": int(free)}
    if act == "drop":
        os.unlink(path)
        have = 0
    elif act == "make":
        if have:
            os.unlink(path)
        have = size if make(path, size) else 0
        since = 0 if have else now   # refused: asked again after the next ROOM_S
    if not size:
        return {"state": "off" if total >= SMALLEST_DISK else "none", "bytes": 0}
    if have:
        return {"state": "kept", "bytes": have}
    out = {"state": "freed" if old.get("state") == "freed" else "none", "bytes": 0}
    out.update({k: old[k] for k in ("freed", "gave", "left") if out["state"] == "freed" and k in old})
    if since:
        out["room_since"] = int(since)
    return out


def table():
    with open("/proc/self/mountinfo") as f:
        return mounts(f.read())


def run(sb, cfg, now=None, where=PLACES):
    """Every minute, before anything that writes. Returns the mount points whose reserve was let go just now."""
    now = now or time.time()
    old = sb.read_json(STATE, {}) or {}
    new, freed = {}, []
    for point, folder, path in places(table(), where):
        was = old.get(point) if isinstance(old.get(point), dict) else {}
        new[point] = step(folder, path, cfg.get("DISK_RESERVE", "auto"), was, now)
        if new[point]["state"] == "freed" and new[point].get("freed") == int(now):
            freed.append(point)
    if new != old:
        sb.write_json(STATE, new, mode=0o644)
    return freed


# ---------- what grew (root, after the reserve was let go; minutes, at idle priority) ----------

SAID = {"/var/lib/docker": "Docker's images, containers and volumes", "/var/lib/containerd": "Docker's images",
        "/nix/store": "the Nix store", "/var/log": "system logs"}


def place_of(path, homes, owners):
    """What a file belongs to, in words: a folder of an owner account, a friend's files (never which: that is theirs),
    or a folder of the system."""
    for home, name in homes.items():
        if path.startswith(home + "/"):
            if name not in owners:
                return f"{name}'s files"
            parts = path[len(home) + 1:].split("/")[:-1]
            deep = 3 if parts[:2] == [".local", "share"] else 2 if parts and parts[0].startswith(".") else 1
            return f"{name}'s " + "/".join(["~", *parts[:deep]])
    for top, words in SAID.items():
        if path.startswith(top + "/"):
            return words
    return "/" + "/".join(path.split("/")[1:-1][:2])


def tally(records, homes, owners, skip=()):
    """{what: bytes} of find's records "inode blocks path". A big file reached twice (a hard link, a folder mounted in a
    second place) counts once."""
    out, seen = {}, set()
    for r in records:
        inode, _, rest = r.partition(" ")
        blocks, _, path = rest.partition(" ")
        if not blocks.isdigit() or path in skip:
            continue
        size = int(blocks) * 512
        if size >= 1 << 20:
            if inode in seen:
                continue
            seen.add(inode)
        what = place_of(path, homes, owners)
        out[what] = out.get(what, 0) + size
    return out


def held_open(dev, user_of, proc="/proc"):
    """{what: bytes} of deleted files on this disk that a program still has open: no folder shows them, and their space
    comes back only when that program ends."""
    out, seen = {}, set()
    for pid in filter(str.isdigit, os.listdir(proc)):
        try:
            fds = os.listdir(f"{proc}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                st = os.stat(f"{proc}/{pid}/fd/{fd}")
                if st.st_nlink or st.st_dev != dev or not stat.S_ISREG(st.st_mode) or st.st_ino in seen:
                    continue
                with open(f"{proc}/{pid}/comm") as f:
                    comm = f.read().strip()
                who = user_of(os.stat(f"{proc}/{pid}").st_uid)
            except OSError:
                continue
            seen.add(st.st_ino)
            what = f"deleted files that {comm} ({who}) still has open"
            out[what] = out.get(what, 0) + st.st_blocks * 512
    return out


def grew(point, homes, owners, user_of, now=None, most=4, timeout=600):
    """[[bytes, what]], biggest first: files on this disk that were made or changed in the last day."""
    since = int((now or time.time()) - GREW_S)
    p = subprocess.Popen(["find", point, "-xdev", "-type", "f", "-newerct", f"@{since}", "-printf", "%i %b %p\\0"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    end = time.monotonic() + timeout

    def records():
        left = b""
        while time.monotonic() < end:
            chunk = p.stdout.read1(1 << 16)
            if not chunk:
                return
            *done, left = (left + chunk).split(b"\0")
            yield from (r.decode(errors="replace") for r in done)
    try:
        out = tally(records(), homes, owners, {path for _, path in PLACES})
    finally:
        p.kill()
        p.wait()
        p.stdout.close()
    for what, n in held_open(os.stat(point).st_dev, user_of).items():
        out[what] = out.get(what, 0) + n
    rows = sorted(([n, what] for what, n in out.items() if n >= WORTH_SAYING), key=lambda r: (-r[0], r[1]))
    return rows[:most]
