"""Per-user cleanup pass. Always executed AS the friend (via setpriv), never as root,
so a symlink planted in a home directory can never make root delete the wrong thing.

Input: a plan dict from the janitor. Output: a report dict.

Projects are the git repositories directly in ~ (and, from older versions, in ~/projects). One is archived only
when it's untouched for PROJECT_TTL_DAYS AND fully backed up to a git remote (backed_up()); nothing else is ever
archived or deleted. Build outputs (node_modules, .venv, target, ...) are only removed when the user is over their
disk budget, and caches only when unused for CACHE_TTL_DAYS or over budget.

Expired projects aren't deleted: they move to ~/.sharedbox/archive/<name>-<date>/<name>/ (with a note,
ARCHIVED.txt), `box restore NAME` puts one back, and archives are deleted ARCHIVE_DAYS later (or first,
when the user is over the disk budget).
"""

import glob
import json
import os
import re
import shutil
import stat
import subprocess
import time

DAY = 86400
ARCHIVE_REL = os.path.join(".sharedbox", "archive")
ARCHIVE_META = "archived.json"
ARCHIVE_NOTE = "ARCHIVED.txt"
ARCHIVE_MIN_KEEP_S = DAY   # an archive is kept at least this long, even over the disk budget

CACHE_DIRS = [
    ".cache", ".npm/_cacache", ".npm/_npx", ".gradle/caches", ".gradle/wrapper/dists",
    ".gradle/daemon", ".gradle/native", ".m2/repository", ".cargo/registry", ".cargo/git",
    "go/pkg/mod", ".bun/install/cache", ".local/share/pnpm/store", ".yarn/berry/cache",
    ".android/cache", ".konan/cache", ".nuget/packages", ".pub-cache/hosted",
    ".rustup/downloads", ".rustup/tmp",
]

# caches whose children are separate things that age on their own: one entry per browser build, so an old
# Playwright revision goes once nothing has used it for CACHE_TTL_DAYS, even though the folder itself is in use
CACHE_NESTED = [".cache/ms-playwright", ".cache/puppeteer", ".cache/treehouse/browsers"]

# content-addressed caches that are used every day (so never stale as a whole) and grow forever: their own tool
# removes what nothing refers to any more. (tool, args, cache dir it cleans)
NATIVE_PRUNERS = [
    ("uv", ["cache", "prune"], ".cache/uv"),
    ("pnpm", ["store", "prune"], ".local/share/pnpm/store"),
]

# directory name -> marker files; empty tuple = always a build artifact
ARTIFACTS = {
    "node_modules": (), ".next": (), ".nuxt": (), ".turbo": (), ".parcel-cache": (),
    ".svelte-kit": (), ".angular": (), ".dart_tool": (), ".cxx": (), ".gradle": (),
    "__pycache__": (), ".pytest_cache": (), ".mypy_cache": (), ".ruff_cache": (),
    ".vite": (), ".expo": (),
    "build": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
              "pubspec.yaml"),
    "target": ("Cargo.toml", "pom.xml"),
    ".venv": (), "venv": (),
}
# top-level folders in ~ that are never projects
HOME_SKIP = {"keep", "services", "go", "opt", "Downloads", "snap", "projects"}
LEGACY_PROJECTS = "projects"  # older versions kept projects in ~/projects/<name>

TMP_SKIP_PREFIX = ("tmux-", "ssh-", ".X11-unix", ".ICE-unix", "systemd-private", "snap-private")


def _lstat(p):
    try:
        return os.lstat(p)
    except OSError:
        return None


IDLE_FOLDER = "treehouse-idle"   # on a second drive: idle folders from /tmp (lib/sbdrives.py)


def on_other_drive(path):
    """A link to an idle folder on a second drive that is mounted: lib/sbdrives.py removes both together. With the drive gone
    the link leads nowhere and ages like anything else in /tmp. Never looks at the drive itself: it may not answer."""
    try:
        target = os.readlink(path)
        top, found, _ = target.partition(f"/{IDLE_FOLDER}/{os.getuid()}/")
        if not found:
            return False
        with open("/proc/self/mountinfo") as f:
            return any(ln.split()[4] == top for ln in f)
    except (OSError, IndexError):
        return False


def _is_real_dir(p):
    st = _lstat(p)
    return st is not None and stat.S_ISDIR(st.st_mode)


def tree_size(path):
    total = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_blocks * 512
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except OSError:
            pass
    return total


def freeable_size(path):
    """Bytes that come back when this tree goes. uv and pnpm link files from their cache into projects: such a file stays
    on the disk until its last link goes, so it only counts when all its links are in here."""
    total = 0
    linked = {}  # (device, inode) -> [links not seen yet, bytes]
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        total += st.st_blocks * 512
                        stack.append(e.path)
                    elif st.st_nlink == 1:
                        total += st.st_blocks * 512
                    else:
                        linked.setdefault((st.st_dev, st.st_ino), [st.st_nlink, st.st_blocks * 512])[0] -= 1
        except OSError:
            pass
    return total + sum(size for left, size in linked.values() if left <= 0)


def last_used(path):
    """Newest sign of use in a tree: file mtime/atime and directory mtime.
    Directory atime is ignored because merely listing a directory (du, our own scans)
    bumps it; stat-ing files never changes their atime."""
    st = _lstat(path)
    if st is None:
        return 0.0
    if not stat.S_ISDIR(st.st_mode):
        return max(st.st_mtime, st.st_atime)
    newest = st.st_mtime
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        newest = max(newest, st.st_mtime)
                        stack.append(e.path)
                    else:
                        newest = max(newest, st.st_mtime, st.st_atime)
        except OSError:
            pass
    return newest


def is_artifact(dirpath, name):
    if name not in ARTIFACTS:
        return False
    if name in (".venv", "venv"):
        return os.path.exists(os.path.join(dirpath, name, "pyvenv.cfg"))
    markers = ARTIFACTS[name]
    return not markers or any(os.path.exists(os.path.join(dirpath, m)) for m in markers)


def scan_project(path):
    """-> (size, newest_mtime, [(artifact_path, size)])"""
    size, newest, artifacts = 0, 0.0, []
    st = _lstat(path)
    if st:
        newest = st.st_mtime
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size += st.st_blocks * 512
                    if stat.S_ISDIR(st.st_mode):
                        if is_artifact(d, e.name):
                            a = tree_size(e.path)
                            size += a
                            artifacts.append((e.path, a))
                        else:
                            newest = max(newest, st.st_mtime)
                            stack.append(e.path)
                    else:
                        # reads count as use too (file atime; our scans only stat, never read)
                        newest = max(newest, st.st_mtime, st.st_atime)
        except OSError:
            pass
    return size, newest, artifacts


def my_exes():
    out = set()
    me = os.getuid()
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                if os.stat(f"/proc/{pid}").st_uid == me:
                    out.add(os.readlink(f"/proc/{pid}/exe"))
            except OSError:
                pass
    return out


def my_paths():
    """Paths this user's own processes are using: cwd, executable, absolute paths in
    their command line, and open files. A server started from anywhere (nohup, tmux,
    `node ~/projects/x/server.js`) thereby protects the project it runs from.
    Other users' /proc entries are unreadable anyway."""
    out = set()
    me = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        base = f"/proc/{pid}"
        try:
            if os.stat(base).st_uid != me:
                continue
            out.add(os.readlink(base + "/cwd"))
            out.add(os.readlink(base + "/exe"))
            with open(base + "/cmdline", "rb") as f:
                for arg in f.read().decode(errors="replace").split("\0"):
                    for part in (arg, arg.partition("=")[2]):
                        if part.startswith("/"):
                            out.add(os.path.normpath(part))
            for fd in os.listdir(base + "/fd"):
                t = os.readlink(f"{base}/fd/{fd}")
                if t.startswith("/"):
                    out.add(t.removesuffix(" (deleted)"))
        except OSError:
            pass
    return out


def service_paths(home):
    """Paths referenced by this user's `box serve` units (WorkingDirectory and absolute
    paths in ExecStart). Counted even while the service is stopped, failed, or between
    restarts, so a registered server's project is never deleted. `box serve rm` releases it."""
    import shlex
    out = set()
    udir = os.path.join(home, ".config", "systemd", "user")
    try:
        names = [n for n in os.listdir(udir) if n.startswith("sb-") and n.endswith(".service")]
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(udir, n)) as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, val = line.partition("=")
            val = val.replace("$$", "$").replace("%%", "%")
            if key == "WorkingDirectory":
                out.add(os.path.normpath(val))
            elif key == "ExecStart":
                try:
                    args = shlex.split(val)
                except ValueError:
                    continue
                for arg in args:
                    for part in (arg, arg.partition("=")[2]):
                        if part.startswith("/"):
                            out.add(os.path.normpath(part))
    return out


def _inside(path, cwds):
    p = path.rstrip("/") + "/"
    return any((c + "/").startswith(p) for c in cwds)


def remove(path, dry_run):
    st = _lstat(path)
    if st is None:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        size = st.st_blocks * 512
        if not dry_run:
            os.unlink(path)
        return size
    size = tree_size(path)
    if dry_run:
        return size

    def onexc(fn, p, exc):
        # read-only trees (go module cache) — make writable and retry once
        try:
            os.chmod(os.path.dirname(p), 0o700)
            if os.path.isdir(p) and not os.path.islink(p):
                os.chmod(p, 0o700)
            fn(p)
        except OSError:
            pass

    shutil.rmtree(path, onexc=onexc)
    return size


# ---------- projects ----------

def _git(path, *args):
    r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:200] or f"git {args[0]} failed")
    return r.stdout


def is_git_repo(path):
    return os.path.isdir(os.path.join(path, ".git"))


REGENERABLE = set(ARTIFACTS) | {"dist", "out", ".cache", "coverage", ".nyc_output", "tmp", ".tox", ".eggs"}
REGENERABLE_SUFFIXES = (".pyc", ".pyo", ".log", ".tsbuildinfo", ".egg-info", ".egg-info/")


def _regenerable(rel):
    parts = [x for x in rel.split("/") if x]
    return any(x in REGENERABLE for x in parts) or rel.endswith(REGENERABLE_SUFFIXES) or parts[-1:] == [".DS_Store"]


def backed_up(path):
    """True only if everything in the repo is on a git remote: at least one remote, a clean work tree (untracked
    files count as not backed up), no local branch commits missing from the remotes, no stash, the same for every
    submodule. Any doubt -> False."""
    if not is_git_repo(path):
        return False
    try:
        if not _git(path, "remote").split():
            return False
        if _git(path, "status", "--porcelain", "--untracked-files=all").strip():
            return False
        # ignored files are only fine when they're regenerable build output (.env, local DB data etc. are not)
        for line in _git(path, "status", "--porcelain", "--ignored=matching", "--untracked-files=all").splitlines():
            if line.startswith("!! ") and not _regenerable(line[3:].strip().strip('"')):
                return False
        if _git(path, "rev-list", "HEAD", "--branches", "--not", "--remotes").strip():  # HEAD: detached commits
            return False
        if _git(path, "stash", "list").strip():
            return False
        # a submodule's own commits and stashes live only in this repo's .git/modules until pushed to its remote
        if _git(path, "submodule", "--quiet", "foreach", "--recursive",
                "git rev-list HEAD --branches --not --remotes; git stash list").strip():
            return False
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False
    return True


# ---------- agents' worktrees ----------
# Coding agents make a git worktree per task (Claude Code's subagents and workflows in <repo>/.claude/worktrees/, T3's
# threads in ~/.t3/worktrees/<project>/, Codex in ~/.codex/worktrees/). They keep one whenever the agent committed in
# it, and nothing removes them later, so a busy project collects dozens of full copies (each with its own
# node_modules). One is removed only when nothing in it exists anywhere else: see worktree_verdict().
WORKTREE_GLOBS = (".t3/worktrees/*/*", ".codex/worktrees/*/*", "*/.claude/worktrees/*", "*/*/.claude/worktrees/*",
                  "*/*/*/.claude/worktrees/*")
T3_THREAD_KEEP_DAYS = 30   # a T3 worktree also stays while its thread was used this recently (it may be reopened)
IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")


def find_worktrees(home):
    out = []
    for pat in WORKTREE_GLOBS:
        for p in sorted(glob.glob(os.path.join(home, pat))):
            if _is_real_dir(p) and os.path.isfile(os.path.join(p, ".git")):
                out.append(p)
    return out


def t3_recent_worktrees(home, now, days=T3_THREAD_KEEP_DAYS):
    """Worktree paths of T3 threads (not deleted) used in the last `days`; None when T3's database can't be read
    (then every T3 worktree is kept)."""
    import sqlite3
    db = os.path.join(home, ".t3", "userdata", "statev2.sqlite")
    if not os.path.exists(db):
        return set()
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - days * DAY))
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute("SELECT payload_json FROM orchestration_v2_projection_threads "
                               "WHERE deleted_at IS NULL AND updated_at >= ?", (cutoff,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    out = set()
    for (pj,) in rows:
        try:
            wt = json.loads(pj).get("worktreePath")
        except (ValueError, AttributeError):
            continue
        if isinstance(wt, str) and wt:
            out.add(os.path.normpath(wt))
    return out


def worktree_verdict(path, now, idle_days, cwds, t3_recent):
    """(remove?, why). Removed only when ALL hold, and kept at the first doubt: nothing running in it; not locked;
    no merge/rebase/cherry-pick half done; a remote; no changed or untracked files; ignored files only build output
    (an .env or local data keeps it); every commit of its HEAD on a remote; for T3, its thread unused for
    T3_THREAD_KEEP_DAYS; and nothing in it touched for idle_days."""
    if _inside(path, cwds):
        return False, "in use by a running program"
    try:
        with open(os.path.join(path, ".git")) as f:
            gitdir = f.read().strip().removeprefix("gitdir:").strip()
        gitdir = os.path.normpath(os.path.join(path, gitdir))
        if not os.path.isdir(gitdir):
            return False, "its git link is broken"
        if os.path.exists(os.path.join(gitdir, "locked")):
            return False, "locked"
        if any(os.path.exists(os.path.join(gitdir, x)) for x in IN_PROGRESS):
            return False, "a merge, rebase or cherry-pick is half done"
        if not _git(path, "remote").split():
            return False, "the repo has no remote"
        if _git(path, "status", "--porcelain", "--untracked-files=all").strip():
            return False, "changed or new files that aren't committed"
        main = os.path.dirname(os.path.normpath(os.path.join(path, _git(path, "rev-parse", "--git-common-dir").strip())))
        for line in _git(path, "status", "--porcelain", "--ignored=matching", "--untracked-files=all").splitlines():
            rel = line[3:].strip().strip('"')
            if line.startswith("!! ") and not _regenerable(rel) and not _wt_regenerable(rel) \
                    and not _same_file(os.path.join(path, rel), os.path.join(main, rel)):
                return False, f"ignored files that aren't build output ({rel[:60]})"
        ahead = _git(path, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()
        if ahead != "0":
            return False, f"{ahead} commit(s) that aren't on any remote"
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return False, f"couldn't check it ({str(e)[:80]})"
    if "/.t3/worktrees/" in path + "/":
        if t3_recent is None:
            return False, "T3's thread list couldn't be read"
        if os.path.normpath(path) in t3_recent:
            return False, f"its T3 thread was used in the last {T3_THREAD_KEEP_DAYS} days"
    newest = max(_last_edit(path), *(_mtime(os.path.join(gitdir, x)) for x in ("index", "HEAD", "logs/HEAD")))
    idle = (now - newest) / DAY
    if idle < idle_days:
        return False, f"used {idle:.0f} day(s) ago"
    return True, f"clean, every commit on a remote, unused for {idle:.0f} days"


WORKTREE_REGENERABLE = {".wxt", ".output", ".react-router", "playwright-report", "test-results", ".svelte-kit",
                        ".nuxt", ".vercel", "next-env.d.ts"}   # framework build output that shows up in agents' worktrees


def _wt_regenerable(rel):
    return any(x in WORKTREE_REGENERABLE for x in rel.split("/") if x)


def _same_file(a, b):
    """An ignored file the agent copied from the main checkout (an .env.local) is no loss when it's byte-for-byte
    the same as the one still there. Directories and anything different count as different."""
    import filecmp
    try:
        return os.path.isfile(a) and not os.path.islink(a) and os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _last_edit(path):
    """Newest change (mtime) of any file or folder in a worktree, build output left out. Not atime: searches and
    scans across the home read every file, and a program running in it is caught by the in-use check instead."""
    newest, stack = 0.0, [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name == ".git" or e.name in REGENERABLE or e.name in WORKTREE_REGENERABLE:
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest = max(newest, st.st_mtime)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except OSError:
            pass
    return newest


def _mtime(p):
    try:
        return os.stat(p).st_mtime
    except OSError:
        return 0.0


def clean_worktrees(home, now, idle_days, cwds, dry, report_kept=False):
    """Remove the agents' worktrees worktree_verdict() clears, with `git worktree remove` (which itself refuses a
    worktree with changes). [{"path", "bytes", "reason"}] removed (+ kept ones with report_kept)."""
    out = []
    if idle_days <= 0:
        return out
    t3_recent = t3_recent_worktrees(home, now)
    for path in find_worktrees(home):
        ok, why = worktree_verdict(path, now, idle_days, cwds, t3_recent)
        if not ok:
            if report_kept:
                out.append({"path": path, "bytes": 0, "kept": True, "reason": why})
            continue
        size = tree_size(path)
        if not dry:
            try:
                common = os.path.normpath(os.path.join(path, _git(path, "rev-parse", "--git-common-dir").strip()))
                _git(os.path.dirname(common), "worktree", "remove", path)
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                out.append({"path": path, "bytes": 0, "reason": "agent worktree", "error": str(e)[:200]})
                continue
        out.append({"path": path, "bytes": size, "reason": "agent worktree: " + why})
    return out


def find_projects(home):
    """[(name, path)]: git repos directly in ~ (not dot folders, not HOME_SKIP), then ones in ~/projects/."""
    out, seen = [], set()
    for base in (home, os.path.join(home, LEGACY_PROJECTS)):
        if not _is_real_dir(base):
            continue
        for e in sorted(os.scandir(base), key=lambda e: e.name):
            if e.name.startswith(".") or (base == home and e.name in HOME_SKIP) or e.name in seen:
                continue
            if _is_real_dir(e.path) and is_git_repo(e.path):
                seen.add(e.name)
                out.append((e.name, e.path))
    return out


# ---------- archive ----------

def archive_root(home):
    return os.path.join(home, ARCHIVE_REL)


def list_archives(home, archive_days=14):
    """[{name, dir, path, archived_at, until}] for every archived project, newest first."""
    out = []
    root = archive_root(home)
    if not _is_real_dir(root):
        return out
    for e in os.scandir(root):
        if not _is_real_dir(e.path):
            continue
        meta = {}
        try:
            with open(os.path.join(e.path, ARCHIVE_META)) as f:
                meta = json.loads(f.read(1 << 16))
        except (OSError, ValueError):
            pass
        meta = meta if isinstance(meta, dict) else {}
        name = str(meta.get("name") or re.sub(r"-\d{4}-\d{2}-\d{2}(-\d+)?$", "", e.name))
        try:
            at = float(meta.get("archived_at") or _lstat(e.path).st_mtime)
        except (TypeError, ValueError, AttributeError):
            at = 0.0
        out.append({"name": name, "dir": e.path, "path": os.path.join(e.path, name), "archived_at": at,
                    "until": int(at + archive_days * DAY), "git_remote": meta.get("git_remote")})
    out.sort(key=lambda a: -a["archived_at"])
    return out


def git_remote(path):
    """The project's first git remote URL (credentials stripped), or None."""
    if not os.path.isdir(os.path.join(path, ".git")):
        return None
    try:
        r = subprocess.run(["git", "-C", path, "remote"], capture_output=True, text=True, timeout=20)
        names = r.stdout.split()
        if not names:
            return None
        name = "origin" if "origin" in names else names[0]
        r = subprocess.run(["git", "-C", path, "remote", "get-url", name], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    url = re.sub(r"//[^/@\s]*@", "//", r.stdout.strip())
    return url[:300] or None


def archive_project(home, path, name, now, idle_days, archive_days, dry_run):
    """Move the project at `path` into the archive. Returns (archive dir, bytes)."""
    size = tree_size(path)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    root = archive_root(home)
    dest, n = os.path.join(root, f"{name}-{day}"), 2
    while os.path.lexists(dest):
        dest, n = os.path.join(root, f"{name}-{day}-{n}"), n + 1
    if dry_run:
        return dest, size
    remote = git_remote(path)
    os.makedirs(root, mode=0o700, exist_ok=True)
    os.mkdir(dest, 0o700)
    try:
        os.rename(path, os.path.join(dest, name))
    except OSError:
        os.rmdir(dest)
        raise
    until = time.strftime("%a %b %d", time.localtime(now + archive_days * DAY))
    note = (f"~/{name} was archived on {time.strftime('%a %b %d %Y', time.localtime(now))}: nothing in it "
            f"was used for {idle_days:g} days, and everything in it was pushed to git ({remote}).\n\n"
            f"Restore it until {until}: box restore {name}\n"
            f"(or ask your agent: \"restore my project {name}\"), or clone it again from the remote.\n")
    with open(os.path.join(dest, ARCHIVE_NOTE), "w") as f:
        f.write(note)
    with open(os.path.join(dest, ARCHIVE_META), "w") as f:
        json.dump({"name": name, "from": path, "archived_at": int(now), "bytes": size, "idle_days": idle_days,
                   "git_remote": remote}, f)
    return dest, size


def _tool(home, name):
    """The user's own copy of a tool (the janitor runs us with a bare PATH): ~/.local/bin, nvm, pnpm's home."""
    import glob
    path = os.pathsep.join([os.path.join(home, ".local", "bin"), os.path.join(home, ".local", "share", "pnpm"),
                            *sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")),
                                    reverse=True), "/usr/local/bin", "/usr/bin", "/bin"])
    return shutil.which(name, path=path), path


def _tool_running(name):
    """One of my processes is that tool (an install in progress): don't prune under it."""
    me = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != me:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read(4096).split(b"\0")[:2]
        except OSError:
            continue
        if any(os.path.basename(a.decode(errors="replace")) == name for a in argv):
            return True
    return False


def clean_caches(plan, home, now, cwds, over, dry):
    """Caches: entries unused for CACHE_TTL_DAYS, everything when over budget (then native prunes too: those remove
    entries an agent may want again soon, so only when space is really needed). Returns deleted rows."""
    cache_ttl = plan["cache_ttl_days"] * DAY
    tmp_ttl = plan["tmp_ttl_days"] * DAY
    deleted = []

    def rm(path, reason):
        try:
            n = remove(path, dry)
        except OSError as e:
            deleted.append({"path": path, "bytes": 0, "reason": reason, "error": str(e)})
            return 0
        deleted.append({"path": path, "bytes": n, "reason": reason})
        return n

    nested = {os.path.join(home, r) for r in CACHE_NESTED}
    for rel in CACHE_DIRS + CACHE_NESTED:
        d = os.path.join(home, rel)
        if not _is_real_dir(d):
            continue
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if e.path in nested and not over:
                continue  # judged entry by entry below
            if _inside(e.path, cwds):  # a running build/daemon (e.g. ~/.gradle/daemon) is using it
                continue
            if over or plan.get("force_caches") or now - last_used(e.path) > cache_ttl:
                rm(e.path, "cache" + (" (over budget)" if over else ""))

    for name, args, rel in NATIVE_PRUNERS:
        d = os.path.join(home, rel)
        exe, path = _tool(home, name)
        if not over or dry or not exe or not _is_real_dir(d) or _tool_running(name):
            continue
        before = freeable_size(d)
        try:
            subprocess.run([exe, *args], cwd=home, env={**os.environ, "PATH": path, "UV_LOCK_TIMEOUT": "10"}, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            deleted.append({"path": d, "bytes": 0, "reason": f"{name} prune", "error": str(e)[:200]})
            continue
        freed = max(0, before - freeable_size(d))
        if freed:
            deleted.append({"path": d, "bytes": freed, "reason": f"{name} prune (entries nothing uses)"})

    # 2. /tmp and /var/tmp leftovers owned by me
    me = os.getuid()
    claude_dir = f"claude-{me}"
    for t in plan.get("tmp_dirs", ["/tmp", "/var/tmp"]):
        try:
            entries = list(os.scandir(t))
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(TMP_SKIP_PREFIX):
                continue
            st = _lstat(e.path)
            if not st or st.st_uid != me or stat.S_ISSOCK(st.st_mode) or on_other_drive(e.path):
                continue
            # Claude Code nests every project's scratchpad under one /tmp/claude-<uid> folder, so the parent stays
            # hot while any session runs; judge each child folder on its own so dead scratchpads don't sit in tmpfs RAM.
            if e.name == claude_dir and stat.S_ISDIR(st.st_mode):
                try:
                    children = list(os.scandir(e.path))
                except OSError:
                    continue
                for c in children:
                    cst = _lstat(c.path)
                    if not cst or cst.st_uid != me or stat.S_ISSOCK(cst.st_mode):
                        continue
                    if now - last_used(c.path) > tmp_ttl and not _inside(c.path, cwds):
                        rm(c.path, "tmp")
                continue
            if now - last_used(e.path) > tmp_ttl and not _inside(e.path, cwds):
                rm(e.path, "tmp")

    # 2b. old T3 Code versions (~360 MB each): keep the 2 newest and anything running
    vdir = os.path.join(home, ".t3", "runtime", "versions")
    if _is_real_dir(vdir):
        exes = my_exes()
        vers = sorted((e for e in os.scandir(vdir) if _is_real_dir(e.path)),
                      key=lambda e: _lstat(e.path).st_mtime, reverse=True)
        for e in vers[2:]:
            if not any(x.startswith(e.path + "/") for x in exes):
                rm(e.path, "old T3 Code version")

    return deleted


# ---------- agent scratch in /tmp (the janitor tick, hourly) ----------
# /tmp is in RAM on most machines, and Claude Code keeps a scratch folder per agent session in
# /tmp/claude-<uid>/<project>/<session>/: gigabytes between restarts. A session's folder (or a loose file there)
# goes once nothing in it was changed for SCRATCH_CLEAN_HOURS (change time counts too: a freshly unpacked archive
# keeps its old dates) and no process of the account has it open or works in it. A shared /tmp/.pnpm-store goes
# after SCRATCH_PNPM_HOURS untouched while no pnpm runs.

SCRATCH_PNPM = "/tmp/.pnpm-store"
SCRATCH_PNPM_HOURS = 12


def _changed_since(path, cutoff):
    """Was anything in this tree (itself included) changed at or after `cutoff`? Stops at the first sign. A folder
    that can't be read counts as changed (never delete what wasn't looked at)."""
    st = _lstat(path)
    if st is None:
        return False
    if max(st.st_mtime, st.st_ctime) >= cutoff:
        return True
    stack = [path] if stat.S_ISDIR(st.st_mode) else []
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if max(st.st_mtime, st.st_ctime) >= cutoff:
                        return True
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except OSError:
            return True
    return False


def _remove_tree(path):
    """remove(), after making every folder in it writable (unpacked node trees, Go modules come read-only)."""
    me = os.getuid()
    for d, subdirs, _ in os.walk(path):
        for n in subdirs:
            p = os.path.join(d, n)
            st = _lstat(p)
            if st and stat.S_ISDIR(st.st_mode) and st.st_uid == me and st.st_mode & 0o700 != 0o700:
                try:
                    os.chmod(p, st.st_mode | 0o700)
                except OSError:
                    pass
    return remove(path, False)


def _pnpm_running():
    """Any pnpm on the machine (anyone's: /proc command lines are readable)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read(4096).split(b"\0")[:3]
        except OSError:
            continue
        if any(os.path.basename(a).split(b".")[0] == b"pnpm" for a in argv):
            return True
    return False


def clean_scratch(plan, now=None, base="/tmp", pnpm=SCRATCH_PNPM):
    """Delete this account's stale agent scratch (see above). plan: {"hours": SCRATCH_CLEAN_HOURS}. Rows deleted."""
    hours = float(plan.get("hours") or 0)
    if hours <= 0:
        return []
    now, me = now or time.time(), os.getuid()
    cutoff = now - hours * 3600
    in_use = my_paths()
    deleted = []

    def rm(path, why):
        try:
            deleted.append({"path": path, "bytes": _remove_tree(path), "reason": why})
        except OSError as e:
            deleted.append({"path": path, "bytes": 0, "reason": why, "error": str(e)[:200]})

    def mine(p, want_dir=None):
        st = _lstat(p)
        return st is not None and st.st_uid == me and (want_dir is None or stat.S_ISDIR(st.st_mode) == want_dir) \
            and not stat.S_ISLNK(st.st_mode)

    root = os.path.join(base, f"claude-{me}")
    try:
        tops = sorted(os.scandir(root), key=lambda e: e.name) if mine(root, True) else []
    except OSError:
        tops = []
    for top in tops:
        if not mine(top.path):
            continue
        if not mine(top.path, True):  # a loose file next to the project folders
            if not _changed_since(top.path, cutoff) and not _inside(top.path, in_use):
                rm(top.path, "agent scratch")
            continue
        try:
            kids = list(os.scandir(top.path))
        except OSError:
            continue
        for k in kids:  # one agent session's folder (or a loose file) each
            if mine(k.path) and not _changed_since(k.path, cutoff) and not _inside(k.path, in_use):
                rm(k.path, "agent scratch")
        try:  # a project folder left empty and untouched (one just emptied here waits for the next pass)
            if not os.listdir(top.path) and not _changed_since(top.path, cutoff):
                os.rmdir(top.path)
        except OSError:
            pass
    pcut = now - max(hours, SCRATCH_PNPM_HOURS) * 3600
    if mine(pnpm, True) and not _changed_since(pnpm, pcut) and not _inside(pnpm, in_use) and not _pnpm_running():
        rm(pnpm, "pnpm store in /tmp")
    return deleted


def run_scratch_pass(plan):
    deleted = clean_scratch(plan)
    return {"deleted": deleted, "freed": sum(d["bytes"] for d in deleted)}


def run_cache_pass(plan):
    """Owner accounts: caches, tmp leftovers and old T3 versions only. Their projects are never archived and they
    have no enforced budget, but caches that nothing uses still go."""
    home = os.path.expanduser("~")
    deleted = clean_caches(plan, home, time.time(), my_paths(), False, plan.get("dry_run", False))
    return {"deleted": deleted, "freed": sum(d["bytes"] for d in deleted), "dry_run": plan.get("dry_run", False)}


def run_pass(plan):
    home = os.path.expanduser("~")
    now = time.time()
    dry = plan.get("dry_run", False)
    ttl = plan["project_ttl_days"] * DAY
    warn = plan["warn_days"] * DAY
    usage = plan.get("usage", 0)
    budget = plan.get("budget")
    over = budget is not None and usage > budget
    deleted = []
    cwds = my_paths()
    pinned = service_paths(home)

    def rm(path, reason):
        try:
            n = remove(path, dry)
        except OSError as e:
            deleted.append({"path": path, "bytes": 0, "reason": reason, "error": str(e)})
            return 0
        deleted.append({"path": path, "bytes": n, "reason": reason})
        return n

    deleted += clean_caches(plan, home, now, cwds, over, dry)
    deleted += clean_worktrees(home, now, plan.get("worktree_idle_days", 7), cwds, dry)

    # 3. projects
    projects = []
    for name, path in find_projects(home):
        size, newest, arts = scan_project(path)
        idle = now - newest
        active = _inside(path, cwds) or _inside(path, pinned)
        p = {"name": name, "path": path, "size": size, "idle_days": round(idle / DAY, 1), "idle_s": idle,
             "active": active, "artifacts": arts, "newest": newest, "backed_up": False}
        if not active and idle > ttl - plan["warn_days"] * DAY:  # git is only asked about projects near the TTL
            p["backed_up"] = backed_up(path)
        projects.append(p)

    # 3b. archives past ARCHIVE_DAYS are deleted
    archive_days = plan.get("archive_days", 14)
    archives = list_archives(home, archive_days)
    for a in list(archives):
        if now > a["until"]:
            rm(a["dir"], f"archived project {a['name']} expired ({archive_days}d)")
            archives.remove(a)

    freed = sum(d["bytes"] for d in deleted)
    archived = []
    for p in projects:
        if p["active"]:
            continue
        if p["idle_s"] > ttl and p["backed_up"]:   # unrounded: rounding to 0.1 day put some exactly on the TTL
            # moved, not deleted: `box restore NAME` for ARCHIVE_DAYS. Build outputs go now (regenerable).
            for apath, _ in p["artifacts"]:
                freed += rm(apath, "build artifacts of archived project")
            try:
                dest, n = archive_project(home, p["path"], p["name"], now, p["idle_days"], archive_days, dry)
            except OSError as e:
                deleted.append({"path": p["path"], "bytes": 0, "reason": "archive failed", "error": str(e)})
                continue
            p["deleted"] = True
            archived.append({"name": p["name"], "path": dest, "bytes": n})
            archives.insert(0, {"name": p["name"], "dir": dest, "path": os.path.join(dest, p["name"]),
                                "archived_at": now, "until": int(now + archive_days * DAY)})
            continue
        if over:  # build outputs only go when space is really needed
            for apath, _ in p["artifacts"]:
                freed += rm(apath, "build artifacts (over disk budget)")

    # 4. still over budget after the grace period: archives go (oldest first). Projects themselves never: every
    # one that qualifies was archived in step 3, and one whose archive failed stays where it is (deleting it would
    # skip the box restore window, and its ignored local files are gone for good). Archives younger than
    # ARCHIVE_MIN_KEEP_S stay too: they sit in the same home, so archiving frees nothing, and deleting what this
    # pass just archived would leave no time at all for `box restore`.
    if over and plan.get("over_budget_delete"):
        est = usage - freed
        for a in sorted(archives, key=lambda a: a["archived_at"]):
            if est <= budget or now - a["archived_at"] < ARCHIVE_MIN_KEEP_S:
                break
            est -= rm(a["dir"], f"over disk budget, archived project {a['name']}")
            archives.remove(a)

    report_projects = []
    for p in projects:
        if p.get("deleted"):
            continue
        r = {k: p[k] for k in ("name", "size", "idle_days", "active")}
        if not p["active"] and p["backed_up"] and p["idle_days"] * DAY > ttl - warn:
            r["delete_on"] = int(p["newest"] + ttl)
        report_projects.append(r)

    return {"projects": report_projects, "deleted": deleted, "archived": archived,
            "archives": [{"name": a["name"], "until": int(a["until"])} for a in archives],
            "freed": sum(d["bytes"] for d in deleted), "dry_run": dry}
