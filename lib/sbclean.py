"""Per-user cleanup pass. Always executed AS the friend (via setpriv), never as root,
so a symlink planted in a home directory can never make root delete the wrong thing.

Input: a plan dict from the janitor. Output: a report dict.

Projects are the git repositories directly in ~ (and, from older versions, in ~/projects). One is archived only
when it's untouched for PROJECT_TTL_DAYS AND fully backed up to a git remote (backed_up()); nothing else is ever
archived or deleted. A directory name alone never licenses deletion inside a project.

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


def freeable_size(path, *, remaining=None):
    """Bytes that come back when this tree goes. uv and pnpm link files from their cache into projects: such a file stays
    on the disk until its last link goes. A dry run shares remaining counts across the trees it would remove."""
    total = 0
    if remaining is None:
        remaining = {}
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
                        key = (st.st_dev, st.st_ino)
                        left = remaining.get(key, st.st_nlink) - 1
                        if left == 0:
                            del remaining[key]
                            total += st.st_blocks * 512
                        else:
                            remaining[key] = left
        except OSError:
            pass
    return total


def last_used(path, *, keep_git=False):
    """Newest sign of use in a tree: file mtime/atime and directory mtime.
    Directory atime is ignored because merely listing a directory (du, our own scans)
    bumps it; stat-ing files never changes their atime."""
    return _usage(path, keep_git=keep_git)[1]


def _usage(path, *, keep_git, cutoff=None, metadata=False):
    """With a cutoff, stop as soon as an entry must stay. Only a complete
    scan returns a size for removal, counted exactly as tree_size counts it."""
    st = _lstat(path)
    if st is None:
        return None, 0.0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_blocks * 512, max(st.st_mtime, st.st_atime)
    newest = st.st_mtime
    if cutoff is not None and newest >= cutoff:
        return None, newest
    size = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if keep_git and e.name == ".git":
                        return None, float("inf")
                    st = e.stat(follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode):
                        newest = max(newest, st.st_mtime)
                        stack.append(e.path)
                    else:
                        newest = max(newest, st.st_mtime, st.st_atime)
                    if metadata:
                        newest = max(newest, st.st_ctime)
                    if cutoff is not None:
                        if newest >= cutoff:
                            return None, newest
                        size += st.st_blocks * 512
        except OSError:
            return None, float("inf")
    return size if cutoff is not None else None, newest


def scan_project(path):
    """Size and last use, including files in build folders. An incomplete scan keeps the project in place."""
    start = _lstat(path)
    size, newest, stack = 0, start.st_mtime if start else time.time(), [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    st = entry.stat(follow_symlinks=False)
                    size += st.st_blocks * 512
                    newest = max(newest, st.st_mtime)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    else:
                        newest = max(newest, st.st_atime)
        except OSError:
            newest = time.time()
    return size, newest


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
            for item in ("/cwd", "/exe"):
                try:
                    out.add(os.readlink(base + item))
                except OSError:
                    continue
            with open(base + "/cmdline", "rb") as f:
                for arg in f.read().decode(errors="replace").split("\0"):
                    for part in (arg, arg.partition("=")[2]):
                        if part.startswith("/"):
                            out.add(os.path.normpath(part))
            for fd in os.listdir(base + "/fd"):
                try:
                    t = os.readlink(f"{base}/fd/{fd}")
                except OSError:
                    continue  # one closed descriptor must not hide all the ones after it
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


def protected_paths(home, paths):
    paths = set(paths) | service_paths(home)
    return paths | {os.path.realpath(p) for p in paths if p.startswith(home + "/")}


def remove(path, dry_run, *, size=None):
    st = _lstat(path)
    if st is None:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        size = st.st_blocks * 512
        if not dry_run:
            os.unlink(path)
        return size
    if size is None:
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
    if os.path.lexists(path):
        raise OSError("could not remove the whole folder")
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


# These ignored paths may move with the project. Their names alone never allow deletion.
REGENERABLE = {"node_modules", ".next", ".nuxt", ".turbo", ".parcel-cache", ".svelte-kit", ".angular", ".dart_tool",
               ".cxx", ".gradle", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".vite", ".expo",
               "build", "target", ".venv", "venv", "dist", "out", ".cache", "coverage", ".nyc_output", "tmp", ".tox", ".eggs"}
REGENERABLE_SUFFIXES = (".pyc", ".pyo", ".log", ".tsbuildinfo", ".egg-info", ".egg-info/")


def _regenerable(rel):
    parts = [x for x in rel.split("/") if x]
    return any(x in REGENERABLE for x in parts) or rel.endswith(REGENERABLE_SUFFIXES) or parts[-1:] == [".DS_Store"]


# Only whole ignored directories qualify. Use a tool signature as well as the name.
# Sibling manifests identify projects even when a build was interrupted.
JS_LOCKS = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")
JS_TOOLS = {".bin", ".cache", ".vite", ".vite-temp", ".vitest-cache", ".astro"}
BUILD_MARKERS = {
    "node_modules": (".package-lock.json", ".modules.yaml", ".yarn-integrity", ".yarn-state.yml",
                     *("../" + name for name in JS_LOCKS)),
    ".venv": ("pyvenv.cfg",), "venv": ("pyvenv.cfg",),
    "target": ("CACHEDIR.TAG", "../Cargo.toml", "../pom.xml"),
    ".next": ("BUILD_ID", "build-manifest.json", "routes-manifest.json"),
    ".nuxt": ("nuxt.d.ts", "nuxt.json"),
    ".pytest_cache": ("CACHEDIR.TAG",), ".mypy_cache": ("CACHEDIR.TAG",),
    ".ruff_cache": ("CACHEDIR.TAG",), "__pycache__": (),
}
LOCAL_DATA = re.compile(r"^(?:\.env(?:$|[.-])|\.git$)|\.(?:db|sqlite3?|duckdb|mdb|sql|pem|key)(?:$|[-.])", re.I)


def _has_file(folder, names):
    return any((st := _lstat(os.path.join(folder, name))) and stat.S_ISREG(st.st_mode) for name in names)


def _workspace_lock(path):
    # Stop at the nearest checkout, including linked worktrees.
    folder = os.path.dirname(path)
    while folder != "/":
        try:
            git = os.lstat(os.path.join(folder, ".git"))
        except FileNotFoundError:
            folder = os.path.dirname(folder)
            continue
        return (stat.S_ISREG(git.st_mode) or stat.S_ISDIR(git.st_mode)) and _has_file(folder, JS_LOCKS)
    return False


def rebuildable(path, cutoff=None):
    """Return releasable blocks, or None on unfamiliar data, recent use or incomplete evidence."""
    kind = os.path.basename(path)
    if kind not in BUILD_MARKERS or os.path.realpath(path) != path:
        return None
    root = os.lstat(path)
    if not stat.S_ISDIR(root.st_mode):
        return None
    markers = BUILD_MARKERS[kind]
    workspace = bool(markers) and not _has_file(path, markers)
    if workspace and (kind != "node_modules" or not _workspace_lock(path)):
        return None
    if os.path.ismount(path) or (cutoff is not None and root.st_mtime >= cutoff):
        return None
    stack, size = [(path, False)], 0
    while stack:
        folder, installed = stack.pop()
        scope = kind == "node_modules" and os.path.dirname(folder) == path and os.path.basename(folder).startswith("@")
        package_level = kind == "node_modules" and (folder == path or scope)
        with os.scandir(folder) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                if (not installed and LOCAL_DATA.search(entry.name)) or (cutoff is not None and st.st_mtime >= cutoff):
                    return None
                if kind == "__pycache__" and not entry.name.endswith((".pyc", ".pyo")):
                    return None
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev != root.st_dev:
                        return None
                    # Registry packages ship certificates and names like map.key-by.js.
                    # Keep checking every inode for recent use, even inside a package.
                    package = installed
                    if package_level:
                        if workspace and (scope or not (entry.name.startswith("@") or entry.name in JS_TOOLS)):
                            return None
                        package = not workspace and (entry.name == ".pnpm" or _has_file(entry.path, ("package.json",)))
                    stack.append((entry.path, package))
                elif not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                    return None
                elif cutoff is not None and st.st_atime >= cutoff:
                    return None
                elif package_level:
                    if not stat.S_ISLNK(st.st_mode) and (workspace or scope or entry.name not in (
                            *markers, ".pnpm-workspace-state-v1.json", ".pnpm-task-run-state-v1")):
                        return None
                elif folder == path and kind in (".venv", "venv", "target") and (
                        entry.name not in markers and entry.name not in (".gitignore", ".rustc_info.json", ".lock", "lib64")):
                    return None
                if stat.S_ISDIR(st.st_mode) or st.st_nlink == 1:
                    size += st.st_blocks * 512
    after = os.lstat(path)
    return size if os.path.samestat(root, after) and root.st_mtime_ns == after.st_mtime_ns else None


def prune_builds(home, project, now, dry):
    """Under pressure only, after a day unused. Recheck Git and live references after sizing."""
    rows = []
    try:
        _, ignored = _local_changes(project)
        for rel in ignored:
            path = os.path.join(project, rel.rstrip("/"))
            size = rebuildable(path, now - DAY)
            if size is None:
                continue
            # Never remove tracked files, even if they were added to an ignored tree during the walk.
            if (_git(project, "--literal-pathspecs", "ls-files", "-z", "--", rel)
                    or not _git(project, "check-ignore", "--", rel).strip()
                    or _inside(project, protected_paths(home, my_paths()))):
                continue
            n = remove(path, dry, size=size)
            rows.append({"path": path, "bytes": n, "reason": "unused build output"})
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError):
        pass  # incomplete inventory or a concurrent change
    return rows


def _local_changes(path):
    """A clean status can hide edits to assume-unchanged or skip-worktree files. Keep those checkouts.
    Use NUL separators so quoting, whitespace and newlines in ignored names cannot change the verdict."""
    if any(x and not x.startswith("H ") for x in _git(path, "ls-files", "-v", "-z").split("\0")):
        return True, []
    records = _git(path, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "-z",
                   "--ignore-submodules=none", "--ignored=matching", "--untracked-files=all").split("\0")
    return any(r and not r.startswith("!! ") for r in records), [r[3:] for r in records if r.startswith("!! ")]


def backed_up(path, *, deleting=False):
    """True only if everything in the repo is on a git remote: at least one remote, a clean work tree (untracked
    files count as not backed up), no local branch commits missing from the remotes, no stash, the same for every
    submodule. Any doubt -> False."""
    if not _is_real_dir(os.path.join(path, ".git")):
        return False
    try:
        # The common .git holds other worktrees' refs and objects, including detached commits.
        trees = _git(path, "worktree", "list", "--porcelain", "-z").split("\0")
        if sum(line.startswith("worktree ") for line in trees) != 1:
            return False
        if any(os.path.lexists(os.path.join(path, ".git", x)) for x in IN_PROGRESS):
            return False
        if not _git(path, "remote").split():
            return False
        if deleting and os.path.lexists(os.path.join(path, ".git", "modules")):
            return False  # submodules can have ignored data and private refs of their own
        dirty, ignored = _local_changes(path)
        if dirty or any(not _regenerable(rel) for rel in ignored):
            return False
        if deleting and any(rebuildable(os.path.join(path, rel.rstrip("/"))) is None for rel in ignored):
            return False
        if _git(path, "rev-list", "HEAD", "--branches", "--not", "--remotes").strip():  # HEAD: detached commits
            return False
        if _git(path, "stash", "list").strip():
            return False
        # a submodule's own commits and stashes live only in this repo's .git/modules until pushed to its remote
        if _git(path, "submodule", "--quiet", "foreach", "--recursive",
                "git rev-list HEAD --branches --not --remotes; git stash list").strip():
            return False
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError):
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
IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
               "sequencer", "index.lock", "HEAD.lock")


def find_worktrees(home):
    out = []
    for pat in WORKTREE_GLOBS:
        for p in sorted(glob.glob(os.path.join(home, pat))):
            if os.path.relpath(p, home).split(os.sep)[0] in HOME_SKIP or os.path.realpath(p) != p:
                continue
            link = _lstat(os.path.join(p, ".git"))
            if _is_real_dir(p) and link and stat.S_ISREG(link.st_mode):
                out.append(p)
    return out


def t3_recent_worktrees(home, now, days=T3_THREAD_KEEP_DAYS):
    """Recent non-deleted T3 threads' worktrees. No T3 state means no threads.
    If T3 has state but its thread list can't be read, keep every candidate."""
    import sqlite3
    root = os.path.join(home, ".t3")
    db = os.path.join(root, "userdata", "statev2.sqlite")
    if not os.path.isfile(db):
        try:
            state = os.listdir(root)
        except FileNotFoundError:
            return set()
        except OSError:
            return None
        return None if "userdata" in state or "worktrees" in state else set()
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
        except (ValueError, TypeError, AttributeError):
            return None
        if wt is not None and not isinstance(wt, str):
            return None
        if wt:
            out.add(os.path.normpath(wt))
    return out


def worktree_verdict(path, now, idle_days, cwds, t3_recent):
    """(remove?, why). Removed only when ALL hold, and kept at the first doubt: nothing running in it; not locked;
    no merge/rebase/cherry-pick half done; a remote; no changed or untracked files; no unique ignored files;
    every commit of its HEAD on a remote; for T3, its thread unused for T3_THREAD_KEEP_DAYS; and nothing in it
    touched for idle_days."""
    if _inside(path, cwds):
        return False, "in use by a running program or a registered server"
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
        dirty, ignored = _local_changes(path)
        if dirty:
            return False, "changed or new files that aren't committed"
        main = os.path.dirname(os.path.normpath(os.path.join(path, _git(path, "rev-parse", "--git-common-dir").strip())))
        for rel in ignored:
            # git worktree remove silently discards ignored files, even a database inside a build folder.
            here = os.path.join(path, rel.rstrip("/"))
            if _is_real_dir(here) and (rebuildable(here) is not None or _empty_tree(here)):
                continue
            if not _same_file(here, os.path.join(main, rel)):
                return False, f"ignored files without a verified copy ({rel[:60]})"
        ahead = _git(path, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()
        if ahead != "0":
            return False, f"{ahead} commit(s) that aren't on any remote"
    except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError) as e:
        return False, f"couldn't check it ({str(e)[:80]})"
    # T3 can open an existing Claude or Codex worktree in its original location.
    if t3_recent is None:
        return False, "T3's thread list couldn't be read"
    if _inside(path, t3_recent):
        return False, f"its T3 thread was used in the last {T3_THREAD_KEEP_DAYS} days"
    newest = max(_last_edit(path), *(_mtime(os.path.join(gitdir, x)) for x in ("index", "HEAD", "logs/HEAD")))
    idle = (now - newest) / DAY
    if idle < idle_days:
        return False, f"used {idle:.0f} day(s) ago"
    return True, f"clean, every commit on a remote, unused for {idle:.0f} days"


def _empty_tree(path):
    stack = [path]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for e in entries:
                if not e.is_dir(follow_symlinks=False):
                    return False
                stack.append(e.path)
    return True


def _same_file(a, b):
    """An ignored file the agent copied from the main checkout (an .env.local) is no loss when it's byte-for-byte
    the same as the one still there. Directories and anything different count as different."""
    try:
        if os.path.realpath(a) != a or os.path.realpath(b) != b or not os.path.isfile(a) or not os.path.isfile(b):
            return False
        with open(a, "rb") as left, open(b, "rb") as right:
            while True:
                chunk = left.read(65536)
                if chunk != right.read(65536):
                    return False
                if not chunk:
                    return True
    except OSError:
        return False


def _last_edit(path):
    """Newest change (mtime) of any file or folder in a worktree. Not atime: searches and
    scans across the home read every file, and a program running in it is caught by the in-use check instead."""
    newest, stack = _mtime(path), [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name == ".git" and d == path:
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        return float("inf")
                    newest = max(newest, st.st_mtime)
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except OSError:
            return float("inf")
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
    cwds = protected_paths(home, cwds)
    t3_recent = t3_recent_worktrees(home, now)
    # Real removals update st_nlink themselves. A skipped or failed removal must never
    # contribute links to a later checkout's released space.
    remaining = {} if dry else None
    for path in find_worktrees(home):
        ok, why = worktree_verdict(path, now, idle_days, cwds, t3_recent)
        if not ok:
            if report_kept:
                out.append({"path": path, "bytes": 0, "kept": True, "reason": why})
            continue
        size = freeable_size(path, remaining=remaining)
        if not dry:
            try:
                common = os.path.normpath(os.path.join(path, _git(path, "rev-parse", "--git-common-dir").strip()))
                # Sizing a checkout can take minutes. Recheck live activity and git after the scan.
                recent = t3_recent_worktrees(home, now)
                ok, why = worktree_verdict(path, now, idle_days, protected_paths(home, my_paths()), recent)
                if not ok:
                    if report_kept:
                        out.append({"path": path, "bytes": 0, "kept": True, "reason": why})
                    continue
                _git(os.path.dirname(common), "worktree", "remove", path)
            except (OSError, subprocess.SubprocessError, RuntimeError, UnicodeError) as e:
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


def archive_project(home, path, name, now, idle_days, archive_days, dry_run, size=None):
    """Move the project at `path` into the archive. Returns (archive dir, bytes)."""
    if size is None:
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


def _cache_root(home, rel):
    """Every component under home must be a real directory outside a checkout."""
    if os.path.lexists(os.path.join(home, ".git")):
        return False
    path = home
    for part in rel.split("/"):
        path = os.path.join(path, part)
        if not _is_real_dir(path) or os.path.lexists(os.path.join(path, ".git")):
            return False
    return True


def clean_caches(plan, home, now, cwds, dry):
    """Only known tool caches age faster under disk pressure."""
    import sbweekly
    cache_ttl = plan["cache_ttl_days"] * DAY
    tmp_ttl = plan["tmp_ttl_days"] * DAY
    deleted = []

    def rm(path, reason, ttl=None, tools=()):
        size = None
        if ttl is not None:
            if _inside(path, cwds):
                return
            size, newest = _usage(path, keep_git=True, cutoff=now - ttl)
            if size is None or now - newest <= ttl:
                return
            if tools and (any(_tool_running(name) for name in tools) or _inside(path, my_paths())):
                return
        try:
            n = remove(path, dry, size=size)
        except OSError as e:
            deleted.append({"path": path, "bytes": 0, "reason": reason, "error": str(e)})
            return 0
        deleted.append({"path": path, "bytes": n, "reason": reason})
        return n

    nested = {os.path.join(home, r) for r in CACHE_NESTED}
    tools = {os.path.join(home, rel): names for rel, _, names in sbweekly.DIR_TARGETS}
    if plan.get("disk_pressure"):
        # Let package managers decide which entries are unused. Never clean a whole shared store.
        for name, args, rel in (("uv", ["cache", "prune"], sbweekly.UV_DIR),
                                ("pnpm", ["store", "prune"], sbweekly.PNPM_STORE)):
            store = os.path.join(home, rel)
            nested.add(store)
            if (_cache_root(home, rel) and not _inside(store, cwds) and not _tool_running(name)
                    and not _inside(store, my_paths())):
                deleted += sbweekly._native(home, name, args, rel, dry, f"{name} prune")
    for rel in CACHE_DIRS + CACHE_NESTED:
        d = os.path.join(home, rel)
        if (plan.get("disk_pressure") and rel == sbweekly.PNPM_STORE) or not _cache_root(home, rel):
            continue
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if e.path in nested or e.is_symlink():
                continue
            names = tools.get(e.path, tools.get(d, ()))
            rm(e.path, "cache", min(cache_ttl, DAY) if names and plan.get("disk_pressure") else cache_ttl, names)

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
                    rm(c.path, "tmp", tmp_ttl)
                continue
            rm(e.path, "tmp", tmp_ttl)

    # 2b. old T3 Code versions (~360 MB each): keep the 2 newest and anything running
    vdir = os.path.join(home, ".t3", "runtime", "versions")
    if _cache_root(home, ".t3/runtime/versions"):
        exes = my_exes()
        vers = sorted((e for e in os.scandir(vdir) if _is_real_dir(e.path)),
                      key=lambda e: _lstat(e.path).st_mtime, reverse=True)
        for e in vers[2:]:
            if not _inside(e.path, cwds | exes):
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


def _changed_since(path, cutoff, *, keep_git=False):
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
                    if keep_git and e.name == ".git":
                        return True
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        return True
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
            if mine(k.path) and not _changed_since(k.path, cutoff, keep_git=True) and not _inside(k.path, in_use):
                rm(k.path, "agent scratch")
        try:  # a project folder left empty and untouched (one just emptied here waits for the next pass)
            if not os.listdir(top.path) and not _changed_since(top.path, cutoff):
                os.rmdir(top.path)
        except OSError:
            pass
    pcut = now - max(hours, SCRATCH_PNPM_HOURS) * 3600
    if mine(pnpm, True) and not _changed_since(pnpm, pcut, keep_git=True) and not _inside(pnpm, in_use) and not _pnpm_running():
        rm(pnpm, "pnpm store in /tmp")
    return deleted


def run_scratch_pass(plan):
    deleted = clean_scratch(plan)
    return {"deleted": deleted, "freed": sum(d["bytes"] for d in deleted)}


def run_cache_pass(plan):
    """Owner accounts: caches, tmp leftovers and old T3 versions only. Their projects are never archived and they
    have no enforced budget, but caches that nothing uses still go."""
    home = os.path.expanduser("~")
    deleted = clean_caches(plan, home, time.time(), protected_paths(home, my_paths()), plan.get("dry_run", False))
    return {"deleted": deleted, "freed": sum(d["bytes"] for d in deleted), "dry_run": plan.get("dry_run", False)}


def run_pass(plan):
    home = os.path.expanduser("~")
    now = time.time()
    dry = plan.get("dry_run", False)
    ttl = plan["project_ttl_days"] * DAY
    warn = plan["warn_days"] * DAY
    usage = plan.get("usage", 0)
    budget = plan.get("budget")
    over = budget is not None and usage is not None and usage > budget
    if over:
        plan = dict(plan, disk_pressure=True)
    deleted = []
    cwds = protected_paths(home, my_paths())

    deleted += clean_caches(plan, home, now, cwds, dry)
    deleted += clean_worktrees(home, now, plan.get("worktree_idle_days", 7), cwds, dry)

    # 3. projects
    projects = []
    for name, path in find_projects(home):
        active = _inside(path, cwds)
        if plan.get("defer_project_details") and not plan.get("disk_pressure"):
            # A protected project cannot move. For the rest one recent entry
            # rules out both the warning and the move. Only a complete walk
            # may produce an archive candidate or a size for its report.
            size, newest = (None, now) if active else _usage(path, keep_git=False, cutoff=now - ttl + max(0, warn))
            if size is None:
                projects.append({"name": name, "active": active, "details_deferred": True})
                continue
        else:
            size, newest = scan_project(path)
        idle = now - newest
        p = {"name": name, "path": path, "size": size, "idle_days": round(idle / DAY, 1), "idle_s": idle,
             "active": active, "newest": newest, "backed_up": False}
        if not active and idle > ttl - plan["warn_days"] * DAY:  # git is only asked about projects near the TTL
            p["backed_up"] = backed_up(path)
        projects.append(p)

    # Old archives can have been edited, used for a service or linked to a new worktree since they moved.
    def expire(a, reason):
        name, path, folder = a["name"], a["path"], a["dir"]
        if (name in ("", ".", "..", ARCHIVE_NOTE, ARCHIVE_META) or os.path.basename(name) != name
                or os.path.realpath(path) != path or not _is_real_dir(path)):
            return 0
        try:
            extras = set(os.listdir(folder)) - {name}
            if (extras - {ARCHIVE_META, ARCHIVE_NOTE}
                    or any(not stat.S_ISREG(os.lstat(os.path.join(folder, f)).st_mode) for f in extras)
                    or _inside(folder, cwds)):
                return 0
            size = tree_size(folder)
            if (os.listdir(path) and not backed_up(path, deleting=True)) or _inside(folder, protected_paths(home, my_paths())):
                return 0
            if not dry:
                shutil.rmtree(folder)
        except OSError as e:
            deleted.append({"path": folder, "bytes": 0, "reason": reason, "error": str(e)})
            return 0
        deleted.append({"path": folder, "bytes": size, "reason": reason})
        archives.remove(a)
        return size

    # 3b. archives past ARCHIVE_DAYS are deleted
    archive_days = plan.get("archive_days", 14)
    archives = list_archives(home, archive_days)
    for a in list(archives):
        if now > a["until"]:
            expire(a, f"archived project {a['name']} expired ({archive_days}d)")

    archived = []
    for p in projects:
        if p["active"] or p.get("details_deferred"):
            continue
        if plan.get("disk_pressure") and p["idle_s"] > DAY:
            removed = prune_builds(home, p["path"], now, dry)
            deleted.extend(removed)
            p["size"] = max(0, p["size"] - sum(r["bytes"] for r in removed))
        if p["idle_s"] > ttl and p["backed_up"]:   # unrounded: rounding to 0.1 day put some exactly on the TTL
            # Move intact. Even a node_modules or target directory can contain tracked or unique files.
            if not backed_up(p["path"]) or _inside(p["path"], protected_paths(home, my_paths())):
                continue
            try:
                dest, n = archive_project(home, p["path"], p["name"], now, p["idle_days"], archive_days, dry, p["size"])
            except OSError as e:
                deleted.append({"path": p["path"], "bytes": 0, "reason": "archive failed", "error": str(e)})
                continue
            p["deleted"] = True
            archived.append({"name": p["name"], "path": dest, "bytes": n})
            archives.insert(0, {"name": p["name"], "dir": dest, "path": os.path.join(dest, p["name"]),
                                "archived_at": now, "until": int(now + archive_days * DAY)})
            continue

    # 4. still over budget after the grace period: archives go (oldest first). Projects themselves never: every
    # one that qualifies was archived in step 3, and one whose archive failed stays where it is (deleting it would
    # skip the box restore window, and its ignored local files are gone for good). Archives younger than
    # ARCHIVE_MIN_KEEP_S stay too: they sit in the same home, so archiving frees nothing, and deleting what this
    # pass just archived would leave no time at all for `box restore`.
    if over and plan.get("over_budget_delete"):
        est = usage - sum(d["bytes"] for d in deleted)
        for a in sorted(archives, key=lambda a: a["archived_at"]):
            if est <= budget or now - a["archived_at"] < ARCHIVE_MIN_KEEP_S:
                break
            if now <= a["until"]:  # expired ones have already had their check
                est -= expire(a, f"over disk budget, archived project {a['name']}")

    report_projects = []
    for p in projects:
        if p.get("deleted"):
            continue
        if p.get("details_deferred"):
            report_projects.append(p)
            continue
        r = {k: p[k] for k in ("name", "size", "idle_days", "active")}
        if not p["active"] and p["backed_up"] and p["idle_days"] * DAY > ttl - warn:
            r["delete_on"] = int(p["newest"] + ttl)
        report_projects.append(r)

    return {"projects": report_projects, "deleted": deleted, "archived": archived,
            "archives": [{"name": a["name"], "until": int(a["until"])} for a in archives],
            "freed": sum(d["bytes"] for d in deleted), "dry_run": dry}
