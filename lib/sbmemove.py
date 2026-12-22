"""`box me move`: copy the person's own files in ~/me to their main machine, after that role moved.

Nothing here changes, hides or deletes a file by itself, and nothing runs by itself. A move is a copy:
1. Here: list the person's own files (each machine's agent history stays, pulls combine it) and stop at anything a copy can't
   be right about: a file some program has open, a link to outside, a file that can't be read, too little disk there.
2. There: a new folder ~/me/from-NAME-DATE.unfinished. Never merged with, or put over, anything.
3. Both sides read every file again; there it is flushed to disk first. Every name, content and mode must be the same, and
   nothing here may have changed since step 1. That makes a database and its -wal, or a Git repository, one consistent copy
   without opening them (opening a database can change it).
4. Only then it loses the ".unfinished", and a note next to the originals says where the copy is.
Stopped anywhere, the originals are as they were and the copy still says .unfinished. `--remove-original` is the only thing that
deletes: after a yes, file by file, what a new comparison found on the main machine too. Stdlib only.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time

import sbme
import sbsecrets

SPARE = 5 << 30           # free bytes the main machine must have left after the copy
UNFINISHED = ".unfinished"
FOLDER = re.compile(r"from-[A-Za-z0-9._-]{1,63}-\d{4}-\d\d-\d\d(-\d+)?(\.unfinished)?")
NOTE = re.compile(r"COPIED-TO-([A-Za-z0-9._-]{1,63})-AS-(from-[A-Za-z0-9._-]+)\.md")
HISTORY = re.compile(r"(agents|telemetry)\.db(-wal|-shm|-journal)?|agents\.db\.clean-tmp(-wal|-shm|-journal)?|sbme\.py|"
                     r"\.lock|\.clean-lock|\.clean-log|(AGENTS\.md|queries\.md)\.sbme-tmp|"
                     + re.escape(sbsecrets.KEY_FILE) + r"(\.sbme-tmp)?")
RAW_OURS = {"claude", "codex"}   # what sbme.archive_raw makes in ~/me/raw


class Stop(Exception):
    """Why nothing (more) was done, for the person. `items`: the files it is about."""

    def __init__(self, text, items=()):
        items = sorted(items)
        more = [f"... and {len(items) - 20} more"] if len(items) > 20 else []
        super().__init__("\n  ".join([text, *map(printable, items[:20]), *more]))


def printable(name):
    return "".join(c if c.isprintable() else "?" for c in name)


class Peer:
    """Another machine of this person, over SSH. `account`: sign in as this one instead of the usual one."""

    def __init__(self, name, dest, ssh_opts=(), account=""):
        self.name, self.dest = name, dest
        self.ssh = ["ssh", *ssh_opts, *(["-l", account] if account else [])]

    def call(self, *args, timeout=60):
        """What `box _me-move ARGS` says there, or None (no answer, no account, an older version). A machine that goes away is
        noticed by SSH itself, so reading a big folder has no time limit."""
        try:
            r = subprocess.run([*self.ssh, self.dest, shlex.join(["box", "_me-move", *args])], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=timeout)
            d = json.loads(r.stdout) if r.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        return d if isinstance(d, dict) else None

    def send(self, src, paths, folder):
        """Copy exactly `paths` into ~/me/FOLDER there. "" or what went wrong."""
        return copy(src, paths, f"{self.dest}:me/{folder}/", ["-z", "-e", shlex.join(self.ssh)])


def copy(src, paths, dst, args=(), run=()):
    # not -a: the account's numbers may differ between machines. No -r: only what was listed and checked.
    # "./": it takes a line that starts with # for a comment, also in a list like this one.
    r = subprocess.run([*sbme.NICE, *run, "rsync", "-lptHSX", "--from0", "--files-from=-", *args, src + "/", dst],
                       input=b"\0".join(b"./" + os.fsencode(p) for p in paths), capture_output=True)
    return "" if r.returncode == 0 else (r.stderr.decode(errors="replace").strip().splitlines() or ["no reason given"])[0][:300]


# ---------- reading folders ----------

def look(top, start):
    """({path: lstat}, [what can't be read]) of everything under `start`, links not followed."""
    found, bad, todo = {}, [], list(start)
    while todo:
        rel = todo.pop()
        p = os.path.join(top, rel)
        try:
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                todo += [os.path.join(rel, n) for n in os.listdir(p)]
        except OSError as e:
            bad.append(f"{rel}: {e.strerror}")
            continue
        found[rel] = st
    return found, bad


def stamp(st):
    """Changes whenever a file does. A folder's own times also change when treehouse adds history to it."""
    return (st.st_mode,) if stat.S_ISDIR(st.st_mode) else (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def contents(top, found, flush=False):
    """{path: [kind, mode, content, attributes]}. flush: on disk first, and read back from there."""
    out = {}
    for rel, st in found.items():
        p, kind = os.path.join(top, rel), stat.S_IFMT(st.st_mode)
        if kind == stat.S_IFLNK:
            out[rel] = ["link", 0, os.readlink(p), {}]
            continue
        text = ""
        if kind == stat.S_IFREG:
            with open(p, "rb", opener=lambda n, f: os.open(n, f | os.O_NOFOLLOW)) as f:
                if flush:
                    os.fsync(f.fileno())
                    os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                text = hashlib.file_digest(f, "sha256").hexdigest()
        elif flush:
            sync(p)
        out[rel] = ["folder" if kind == stat.S_IFDIR else "file" if kind == stat.S_IFREG else "special", stat.S_IMODE(st.st_mode),
                    text, {k: os.getxattr(p, k).hex() for k in sorted(os.listxattr(p)) if k.startswith("user.")}]
    return out


def in_use(path):
    """True while any program has the file open for writing, whichever account or container it runs in: the kernel then
    refuses a read lease. Given back at once, so nobody is held up."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)      # ignored; the default would end this program
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        return False
    except OSError as e:
        if e.errno == errno.EAGAIN:
            return True
        raise
    finally:
        os.close(fd)


def own(me):
    """(what in ~/me is the person's, what is left out though treehouse's history isn't it)."""
    names, left, guides = [], [], []
    for n in sorted(os.listdir(me)):
        p = os.path.join(me, n)
        if n == sbme.RAW_DIR and os.path.isdir(p) and not os.path.islink(p):
            names += [os.path.join(n, x) for x in sorted(os.listdir(p)) if x not in RAW_OURS]
        elif FOLDER.fullmatch(n) and n.endswith(UNFINISHED):
            left.append(n)
        elif n in ("AGENTS.md", "queries.md", "CLAUDE.md") and _shipped(p):
            guides.append(n)
        elif not HISTORY.fullmatch(n) and not NOTE.fullmatch(n):
            names.append(n)
    return names + (guides if ".git" in names else []), left     # a repository is copied whole


def _shipped(p):
    if os.path.islink(p):
        return os.path.basename(p) == "CLAUDE.md" and os.readlink(p) == "AGENTS.md"
    try:
        with open(p, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest() in sbme.OLD_GUIDES
    except OSError:
        return False


def elsewhere(me, found):
    """(links, Git files) that point at something the copy won't have, or have it written with this machine's paths."""
    links, git = [], []
    for rel, st in found.items():
        p, name = os.path.join(me, rel), os.path.basename(rel)
        if stat.S_ISLNK(st.st_mode):
            to = os.readlink(p)
            if os.path.isabs(to) or os.path.normpath(os.path.join(os.path.dirname(rel), to)) not in found:
                links.append(f"{rel} -> {to}")
        elif stat.S_ISREG(st.st_mode) and (name == ".git" or rel.endswith("objects/info/alternates")
                                          or re.search(r"(^|/)worktrees/[^/]+/gitdir$", rel)):
            with open(p, errors="replace") as f:
                for to in f.read(1 << 16).splitlines():
                    to = to.removeprefix("gitdir: ")
                    base = os.path.dirname(rel) if name == ".git" else rel.removesuffix("/info/alternates")
                    if os.path.isabs(to) or name != "gitdir" and os.path.normpath(os.path.join(base, to)) not in found:
                        git.append(f"{rel} -> {to}")
    return links, git


def survey(me, links=False):
    """({path: lstat}, left out) of what a copy takes. Stop when it couldn't be right."""
    if os.path.islink(me):
        raise Stop("~/me is a link to another folder, so it is left alone. Copy that folder yourself.")
    if not os.path.isdir(me):
        return {}, []
    names, left = own(me)
    found, bad = look(me, names)
    if any(n.startswith(sbme.RAW_DIR + "/") for n in names):
        found[sbme.RAW_DIR] = os.lstat(os.path.join(me, sbme.RAW_DIR))
    busy = []
    for rel, st in found.items():
        if stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            bad.append(f"{rel}: a pipe, socket or device, not a file")
        elif st.st_uid != os.getuid():
            bad.append(f"{rel}: belongs to another account")
        else:
            try:
                if in_use(os.path.join(me, rel)):
                    busy.append(rel)
            except OSError as e:
                bad.append(f"{rel}: can't be read, or whether it is in use can't be told ({e.strerror})")
    if bad:
        raise Stop("Nothing was changed. These can't be copied as they are; put them right or move them out of ~/me first:", bad)
    if busy:
        raise Stop("Nothing was changed. A program has these open for writing (`lsof FILE` names it). Close it, then try again:", busy)
    away = sum(elsewhere(me, found), [])
    if away and not links:
        raise Stop("Nothing was changed. These point at something that won't be in the copy, or by a path of this machine, so they "
                   "may not work there. To copy them as they are, add --links:", away)
    return found, left


def changed(a, b):
    return [n for n in a.keys() | b.keys() if n not in a or n not in b or stamp(a[n]) != stamp(b[n])]


# ---------- the main machine's side ----------

def answer(home, who, op, arg=""):
    """`box _me-move OP`, asked by another machine of this person. Only ever adds a new folder, or renames that one."""
    me = os.path.join(home, sbme.ME_DIR)
    if op == "where":
        return dict(who, free=shutil.disk_usage(home).free, link=os.path.islink(me))
    if os.path.islink(me):
        return {"ok": False}
    if op == "begin":
        base = f"from-{arg}-{time.strftime('%Y-%m-%d')}"
        if not FOLDER.fullmatch(base):
            return {"ok": False}
        os.makedirs(me, mode=0o700, exist_ok=True)
        for i in range(1, 1000):
            name = base + (f"-{i}" if i > 1 else "")
            if not os.path.lexists(os.path.join(me, name)):
                try:
                    os.mkdir(os.path.join(me, name + UNFINISHED), 0o700)
                    return {"ok": True, "folder": name + UNFINISHED}
                except FileExistsError:
                    pass
        return {"ok": False}
    p = os.path.join(me, arg)
    if not FOLDER.fullmatch(arg) or os.path.islink(p) or not os.path.isdir(p):
        return {"ok": False}
    if op == "read":
        found, bad = look(p, os.listdir(p))
        if bad:
            return {"ok": False}
        files = contents(p, found, flush=True)
        sync(p)
        return {"ok": True, "files": files}
    if op == "finish" and arg.endswith(UNFINISHED):
        new = arg.removesuffix(UNFINISHED)
        if os.path.lexists(os.path.join(me, new)):
            return {"ok": False}
        os.rename(p, os.path.join(me, new))        # a folder never replaces a file, or a folder with anything in it
        sync(me)
        sync(home)
        return {"ok": True, "folder": new}
    return {"ok": False}


# ---------- this machine's side ----------

def target(peers, who, account=""):
    """(the main machine, what it says about itself). Stop when there isn't exactly one, or it isn't clear whose ~/me is meant."""
    if who["main"]:
        raise Stop("This is the main machine, so its ~/me is where it belongs. Run this on the machine the files are still on.")
    said = {p: p.call("where") for p in peers}
    mains = [(p, d) for p, d in said.items() if d and d.get("main") is True]
    if not mains:
        silent = ", ".join(p.name for p, d in said.items() if d is None)
        raise Stop("Nothing was changed. No main machine answers" + (f" as {account}" if account else "") + (
                   f". Not reached, no account there, or an older treehouse: {silent}." if silent else "."))
    if len(mains) > 1:
        raise Stop("Nothing was changed. These all say they are the main machine; that has to be settled first (box machines):",
                   [p.name for p, _ in mains])
    peer, d = mains[0]
    there = d.get("account")
    if account and there != account:
        raise Stop(f"Nothing was changed. {peer.name} answers as {there}, not {account}.")
    if not account and (there != who["account"] or len(d.get("accounts") or []) > 1):
        raise Stop(f"Nothing was changed. On {peer.name} the files would go to the ~/me of the account {there}; here you are "
                   f"{who['account']}. Say which account there is meant with --account NAME. Accounts there:",
                   d.get("accounts") or [there])
    if d.get("link"):
        raise Stop(f"Nothing was changed. On {peer.name} ~/me is a link to another folder. Make it a real folder first.")
    return peer, d


def notes(me, machine):
    """Folders on `machine` that copies of this ~/me went to, newest note last."""
    got = [(os.lstat(os.path.join(me, n)).st_mtime_ns, m[2]) for n in (os.listdir(me) if os.path.isdir(me) else ())
           if (m := NOTE.fullmatch(n)) and m[1] == machine]
    return [f for _, f in sorted(got)]


def size(found):
    n = sum(st.st_size for st in found.values())
    files = sum(not stat.S_ISDIR(st.st_mode) for st in found.values())
    return f"{files} file{'' if files == 1 else 's'}, {n / 1e6:.1f} MB"


def move(home, here, who, peers, check=False, links=False, account="", again=False, say=print):
    """Copy the person's own files to the main machine. What was done, in words. Raises Stop."""
    me = os.path.join(home, sbme.ME_DIR)
    peer, there = target(peers, who, account)
    found, left = survey(me, links)
    rest = f" Left out, unfinished copies from another machine: {', '.join(left)}." if left else ""
    if len(who.get("accounts") or []) > 1:
        rest += f" This is about the ~/me of {who['account']} only; other accounts here: " + ", ".join(
            x for x in who["accounts"] if x != who["account"]) + "."
    if not found:
        return "There is nothing of your own in ~/me here, only the agent history, which every machine already combines." + rest
    before = notes(me, peer.name)
    if before and not again:
        raise Stop(f"These files were copied to {peer.name} before: ~/me/{before[-1]} there. To copy everything once more, into "
                   "another new folder, add --again.")
    need = sum(st.st_size + 4096 for st in found.values()) + SPARE
    if need > (there.get("free") or 0):
        raise Stop(f"Nothing was changed. {peer.name} has too little free disk: {need / 1e9:.1f} GB needed (5 GB of it to spare), "
                   f"{(there.get('free') or 0) / 1e9:.1f} GB free.")
    if check:
        return f"Would copy {size(found)} to {peer.name} (account {there['account']}). Nothing was changed." + rest
    say(f"Copying {size(found)} to {peer.name} (account {there['account']}).")
    folder = (peer.call("begin", here) or {}).get("folder")
    if not folder:
        raise Stop(f"Nothing here was changed. {peer.name} didn't make a folder for the copy; try again later.")
    if os.path.lexists(os.path.join(me, folder)):
        raise Stop(f"Nothing was copied. {peer.name} has the very same ~/me as this machine (a shared folder).")
    unsure = (f"Your files here are as they were. What did arrive is on {peer.name} in ~/me/{folder}: not a complete copy, nothing "
              "uses it, and it can be deleted.")
    why = peer.send(me, found, folder)
    if why:
        raise Stop(f"The copy stopped: {why}. {unsure}")
    say("Comparing both sides.")
    try:
        ours = contents(me, found)
        now = survey(me, links)[0]
    except (OSError, Stop) as e:
        raise Stop(f"Something changed in ~/me during the copy. {unsure}\n{e}") from None
    if changed(found, now):
        raise Stop(f"These changed during the copy. {unsure} Try again:", changed(found, now))
    theirs = (peer.call("read", folder, timeout=None) or {}).get("files")
    if theirs is None:
        raise Stop(f"{peer.name} stopped answering before the copy was compared. {unsure}")
    if theirs != ours:
        raise Stop(f"The copy isn't the same as the original. {unsure} Different:",
                   [n for n in ours.keys() | theirs.keys() if ours.get(n) != theirs.get(n)])
    done = (peer.call("finish", folder) or {}).get("folder")
    if not done:
        raise Stop(f"{peer.name} stopped answering at the last step. Your files here are as they were. Look there: "
                   f"~/me/{folder.removesuffix(UNFINISHED)} is a complete copy, ~/me/{folder} is one that was never confirmed.")
    said = f"Copied and compared: {size(found)}, now on {peer.name} in ~/me/{done}."
    try:
        mark(me, peer.name, done)
    except OSError as e:
        return f"{said} The note about it couldn't be written here ({e.strerror}). The originals are still here.{rest}"
    return (f"{said} The originals are still here, with a note next to them; what you change here from now on isn't in the copy. "
            f"To remove the originals, after a clear yes: box me move --remove-original.{rest}")


def mark(me, machine, folder):
    p = os.path.join(me, f"COPIED-TO-{machine}-AS-{folder}.md")
    with open(p, "x") as f:
        f.write(f"A copy of the files in this folder was made on {machine}: ~/me/{folder} there.\n\n"
                "These are the originals. Nothing removes them by itself, and changes made here later are not in that copy.\n"
                "The agent history (agents.db, raw) was not copied: every machine keeps its own and they are combined.\n")
        f.flush()
        os.fsync(f.fileno())
    sync(me)


def remove(home, who, peers, account="", yes=False):
    """Delete the originals whose exact copy is on the main machine right now. One difference anywhere:
    nothing is deleted. Raises Stop."""
    me = os.path.join(home, sbme.ME_DIR)
    peer, _ = target(peers, who, account)
    folder = (notes(me, peer.name) or [""])[-1]
    if not folder:
        raise Stop(f"Nothing was removed. There is no note here of a copy on {peer.name}. Copy first: box me move.")
    if os.path.lexists(os.path.join(me, folder)):
        raise Stop(f"Nothing was removed. ~/me/{folder} is here too, so {peer.name} may have the very same ~/me.")
    found, _ = survey(me, links=True)
    if not found:
        return "There is nothing of your own left in ~/me here."
    git = elsewhere(me, found)[1]
    if git:
        raise Stop("Nothing was removed. These Git repositories have parts outside ~/me; remove them yourself:", git)
    shut = [n for n, st in found.items() if stat.S_ISDIR(st.st_mode) and st.st_mode & 0o300 != 0o300]
    if shut:
        raise Stop("Nothing was removed. These folders are read-only; remove them yourself:", shut)
    theirs = (peer.call("read", folder, timeout=None) or {}).get("files")
    if theirs is None:
        raise Stop(f"Nothing was removed. {peer.name} doesn't have ~/me/{folder} any more, or stopped answering.")
    try:
        ours = contents(me, found)
    except OSError as e:
        raise Stop(f"Nothing was removed. Something is changing in ~/me: {e}") from None
    # folders by kind only: their mode is no reason to keep one, and rmdir never takes a full one
    differ = [n for n, x in ours.items() if (theirs.get(n) or [""])[:1 if x[0] == "folder" else 4] != x[:1 if x[0] == "folder" else 4]]
    if differ:
        raise Stop(f"Nothing was removed. These are not the same in ~/me/{folder} on {peer.name} (changed or moved on one side "
                   "since the copy):", differ)
    if not yes:
        raise Stop(f"Nothing was removed. {size(found)} here are the same in ~/me/{folder} on {peer.name}. Removing them leaves that "
                   "copy as the only one. After a clear yes from the person, add --yes.")
    gone = 0
    for rel, st in found.items():
        p = os.path.join(me, rel)
        if stat.S_ISDIR(st.st_mode):
            continue
        try:       # without the last part: removing one of two names of a file changes the other's ctime
            ok = stamp(os.lstat(p))[:-1] == stamp(st)[:-1] and (stat.S_ISLNK(st.st_mode) or not in_use(p))
            if ok:
                os.unlink(p)
        except OSError:
            ok = False
        if not ok:
            raise Stop(f"Stopped: {printable(rel)} is in use or just changed. Removed before it: {gone}, now only on "
                       f"{peer.name} in ~/me/{folder}. The rest is still here.")
        gone += 1
    for rel in sorted((n for n, st in found.items() if stat.S_ISDIR(st.st_mode)), key=len, reverse=True):
        try:
            os.rmdir(os.path.join(me, rel))
        except OSError:
            pass                                   # something new in it: it stays
    return f"Removed here: {size(found)}. The copy is on {peer.name} in ~/me/{folder}."
