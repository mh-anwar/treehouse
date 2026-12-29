"""Weekly safe cleanup: only things that rebuild themselves.

Two halves:
  run_user(plan)   AS one account (the janitor runs it via setpriv as `box _weekly-clean`; `box clean` runs it for
                   yourself): package-manager and build caches, old Playwright builds, headless Chrome leftovers, and
                   build cache + dangling images of that account's own rootless Docker daemon.
  run_root(plan)   root: build cache + dangling images of the rootful Docker daemon (if there is one) and a
                   journal trim to JOURNAL_KEEP_DAYS / JOURNAL_MAX_SIZE.

Never touched, by construction and re-checked before every deletion (safe_target):
  - Docker volumes (database data), running containers, and anything used in the last 30 days: only build cache
    unused for 7 days, stopped containers and unused images older than 30 days, and untagged images
    (see docker_commands)
  - ~/keep, ~/.claude, ~/.codex, ~/.t3, and anything inside a git repository
  - anything outside the fixed list of cache folders below, and anything reached through a symlink
One more thing goes, by its own rules (mirror_targets): copies of projects that `box run` on another machine keeps
here (~/.sharedbox/mirror/), once unused for MIRROR_KEEP_DAYS and not in use. While the disk is low that is
MIRROR_LOW_DAYS, and the janitor looks at every run instead of once a week.

Nothing here stops a running program: a cache whose tool is running right now (npm, go, pip, chrome, ...) is left
for next week. A Docker daemon that isn't running is never started.

Every function returns rows {"path", "bytes", "reason"} (+ "error"); bytes is what was freed, or in a dry run what
would be (an estimate where the tool can't say in advance: "est" is then set).
"""

import json
import os
import re
import stat
import subprocess
import time

import sbclean
import sbcommon as sb

DAY = 86400
WEEK = 7 * DAY
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# never deleted or descended into, whatever a target list says
PROTECTED = ("keep", ".claude", ".codex", ".t3")

# folders whose whole contents rebuild themselves. (path in ~, reason, tools that must not be running)
DIR_TARGETS = [
    (".npm/_cacache", "npm cache", ("npm", "npx")),
    (".cache/go-build", "Go build cache", ("go",)),
    (".cache/sccache", "sccache", ("sccache",)),
    (".cache/pip", "pip cache", ("pip", "pip3")),
    (".cache/node-gyp", "node-gyp cache", ("node-gyp",)),
    (".cache/google-chrome", "Chrome cache", ("chrome",)),
    (".cache/chromium", "Chromium cache", ("chromium", "chrome")),
]
# folders of per-run leftovers: entries older than a day go (a run in progress keeps its folder)
AGED_TARGETS = [
    (".cache/google-chrome-for-testing-headless", "headless Chrome leftovers", DAY),
]
PLAYWRIGHT = ".cache/ms-playwright"
PW_BUILD_RE = re.compile(r"^([a-z][a-z0-9_]*?)-(\d+)$")   # chromium-1254, chromium_headless_shell-1254, ffmpeg-1013
UV_DIR = ".cache/uv"
PNPM_STORE = ".local/share/pnpm/store"

# every path a deletion may start from; safe_target refuses anything else
ALLOWED = tuple(r for r, *_ in DIR_TARGETS + AGED_TARGETS) + (PLAYWRIGHT, UV_DIR, PNPM_STORE)

BUILD_CACHE_AGE = "168h"   # build cache unused for 7 days
STALE_AGE = "720h"         # stopped containers / unused images created more than 30 days ago


# ---------- the guard ----------

def _in_git_repo(path, home):
    """True if `path` or a folder above it (up to, not including, home) is a git work tree."""
    d = os.path.dirname(path)
    while d.startswith(home + os.sep):
        if os.path.lexists(os.path.join(d, ".git")):
            return True
        d = os.path.dirname(d)
    return os.path.lexists(os.path.join(path, ".git"))


def safe_target(path, home):
    """The last check before anything is deleted. Refuses (returns a reason) unless `path` is inside one of the
    ALLOWED cache folders of `home`, reached without symlinks, outside the PROTECTED folders and outside any git
    repository. Returns None when it's safe."""
    home = os.path.normpath(home)
    path = os.path.normpath(path)
    if not path.startswith(home + os.sep):
        return "outside the home folder"
    rel = os.path.relpath(path, home)
    if rel.split(os.sep, 1)[0] in PROTECTED:
        return "protected folder"
    if not any(rel == a or rel.startswith(a + os.sep) for a in ALLOWED):
        return "not a known cache"
    # every component from home down must be a real folder (or the final entry itself not a symlink)
    cur = home
    parts = rel.split(os.sep)
    for i, p in enumerate(parts):
        cur = os.path.join(cur, p)
        st = sbclean._lstat(cur)
        if st is None:
            return "gone"
        if stat.S_ISLNK(st.st_mode) and i < len(parts) - 1:
            return "reached through a symlink"
    if _in_git_repo(path, home):
        return "inside a git repository"
    return None


# ---------- helpers ----------

def parse_size(s):
    """'1.23GB' / '512kB' / '374.2M' / '0B' -> bytes (docker uses powers of 1000, journalctl powers of 1024)."""
    m = re.match(r"^\s*([\d.]+)\s*([kKMGTP]?)(i?)(B?)\s*$", str(s or ""))
    if not m:
        return 0
    num, unit, binary, b = float(m.group(1)), m.group(2).upper(), m.group(3), m.group(4)
    base = 1024 if (binary or not b) else 1000   # journalctl prints "374.2M" (no B): binary
    return int(num * base ** " KMGTP".index(unit or " ")) if unit else int(num)


def running_tools(uid=None):
    """Basenames of argv[0] and argv[1] of this account's processes (`node /usr/bin/npm` counts as npm)."""
    uid = os.getuid() if uid is None else uid
    out = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read(4096).split(b"\0")[:2]
        except OSError:
            continue
        out.update(os.path.basename(a.decode(errors="replace")) for a in argv if a)
    return out


def _children(d):
    try:
        return sorted(os.scandir(d), key=lambda e: e.name)
    except OSError:
        return []


def playwright_old_builds(pw_dir):
    """Entries of ~/.cache/ms-playwright that a newer build of the same browser replaced. The newest build of each
    browser (chromium, chromium_headless_shell, firefox, webkit, ffmpeg, ...) stays; anything that isn't a
    NAME-NUMBER build folder (Playwright's own bookkeeping: .links, daemon, ...) is never selected."""
    newest, builds = {}, []
    for e in _children(pw_dir):
        m = PW_BUILD_RE.match(e.name)
        if not m or not sbclean._is_real_dir(e.path):
            continue
        kind, rev = m.group(1), int(m.group(2))
        builds.append((kind, rev, e.path))
        newest[kind] = max(newest.get(kind, -1), rev)
    return [p for kind, rev, p in builds if rev < newest[kind]]


def select_targets(home, now=None, running=frozenset(), in_use=frozenset()):
    """(path, reason) of everything the file part of the weekly pass would delete in `home`. Pure selection (no
    deletion), so tests can prove what is and isn't picked. `running`: tool names running now; `in_use`: paths
    this account's processes have open or run from (an old Playwright build still running stays)."""
    now = time.time() if now is None else now
    out = []
    for rel, reason, tools in DIR_TARGETS:
        d = os.path.join(home, rel)
        if not sbclean._is_real_dir(d) or running & set(tools):
            continue
        out += [(e.path, reason) for e in _children(d) if not sbclean._inside(e.path, in_use)]
    for rel, reason, age in AGED_TARGETS:
        d = os.path.join(home, rel)
        if not sbclean._is_real_dir(d):
            continue
        out += [(e.path, reason) for e in _children(d)
                if now - sbclean.last_used(e.path) > age and not sbclean._inside(e.path, in_use)]
    pw = os.path.join(home, PLAYWRIGHT)
    if sbclean._is_real_dir(pw):
        out += [(p, "old Playwright build") for p in playwright_old_builds(pw) if not sbclean._inside(p, in_use)]
    return [(p, r) for p, r in out if safe_target(p, home) is None]


# ---------- box run mirrors ----------

MIRROR_DIR = os.path.join(".sharedbox", "mirror")
MIRROR_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}-[0-9a-f]{10}$")   # sbmulti.mirror_rel: <folder name>-<10 hex>
MIRROR_REASON = "box run copy of a project, unused"
MIRROR_LOW_DAYS = 2.0   # with less than DISK_LOW_FREE_PCT free: a copy costs one more sync, a full disk stops everyone


def mirror_last_used(path, now):
    """When a mirror was last used: its stamps next to it (`.used`, touched by every `box run` there since this
    existed; `.prep`), else the newest file in it (mirrors from before the stamp). Walks the tree only when no stamp
    is recent enough to decide."""
    stamps = [sbclean._lstat(path + ext) for ext in (".used", ".prep")]
    newest = max([st.st_mtime for st in stamps if st is not None] or [0.0])
    return newest if now - newest < 2 * DAY else max(newest, sbclean.last_used(path))


def mirror_targets(home, keep_days, now=None, in_use=frozenset()):
    """(path, reason) of `box run` mirrors (~/.sharedbox/mirror/<name>-<hash>) unused for keep_days, with their stamp
    files. A mirror is only a copy: the project's own machine or git has the real one, and the next `box run` copies
    it again. Never: one in use (a process running in it or with a file open there), a symlink, anything that isn't
    named like a mirror, or anything when keep_days is 0."""
    now = time.time() if now is None else now
    base = os.path.join(home, MIRROR_DIR)
    in_use = set(in_use) | {os.path.realpath(p) for p in in_use}
    if keep_days <= 0 or not sbclean._is_real_dir(os.path.join(home, ".sharedbox")) or not sbclean._is_real_dir(base):
        return []
    out = []
    for e in _children(base):
        stem = e.name.removesuffix(".used").removesuffix(".prep")
        if stem != e.name and MIRROR_RE.match(stem) and sbclean._lstat(os.path.join(base, stem)) is None:
            st = sbclean._lstat(e.path)  # a stamp whose mirror is gone
            if st is not None and stat.S_ISREG(st.st_mode) and now - st.st_mtime > keep_days * DAY:
                out.append((e.path, MIRROR_REASON))
            continue
        if (not MIRROR_RE.match(e.name) or not sbclean._is_real_dir(e.path) or sbclean._inside(e.path, in_use)
                or sbclean._inside(os.path.realpath(e.path), in_use)):
            continue
        if now - mirror_last_used(e.path, now) <= keep_days * DAY:
            continue
        out.append((e.path, MIRROR_REASON))
        out += [(e.path + ext, MIRROR_REASON) for ext in (".used", ".prep")
                if (st := sbclean._lstat(e.path + ext)) is not None and stat.S_ISREG(st.st_mode)]
    return out


def mirror_safe(path, home):
    """The last check before a mirror is deleted (safe_target's job for caches; a mirror may hold a .git, so it has
    its own): directly in ~/.sharedbox/mirror, named like one, nothing on the way a symlink."""
    base = os.path.join(os.path.normpath(home), MIRROR_DIR)
    path = os.path.normpath(path)
    name = os.path.basename(path)
    stem = name.removesuffix(".used").removesuffix(".prep")
    if os.path.dirname(path) != base or not MIRROR_RE.match(stem):
        return "not a box run copy"
    for p in (os.path.dirname(base), base, path):
        st = sbclean._lstat(p)
        if st is None:
            return "gone"
        if stat.S_ISLNK(st.st_mode):
            return "reached through a symlink"
    return None


def mirror_pass(home, plan, dry, in_use, paths_now=None):
    """Delete what mirror_targets picked. Right before each mirror goes, it is checked again with fresh numbers
    (a `box run` may have started in it since the scan); if it's in use or used now, it and its stamps stay.
    paths_now: injectable for tests (default sbclean.my_paths)."""
    keep = float(plan.get("mirror_keep_days", 7) or 0)
    rows, kept = [], set()
    for path, reason in mirror_targets(home, keep, in_use=in_use):
        stem = path.removesuffix(".used").removesuffix(".prep")
        if mirror_safe(path, home) or stem in kept:
            continue
        if path == stem and sbclean._is_real_dir(path):
            fresh = (paths_now or sbclean.my_paths)()
            fresh = set(fresh) | {os.path.realpath(p) for p in fresh}
            if (sbclean._inside(os.path.realpath(path), fresh) or sbclean._inside(path, fresh)
                    or time.time() - mirror_last_used(path, time.time()) <= keep * DAY):
                kept.add(stem)
                continue
        try:
            rows.append({"path": path, "bytes": sbclean.remove(path, dry), "reason": reason})
        except OSError as e:
            rows.append({"path": path, "bytes": 0, "reason": reason, "error": str(e)[:200]})
    return rows


# ---------- docker ----------

def docker_bin():
    """The real docker CLI (no wrapper), or None."""
    return sb.real_docker()


CONTAINERS_REASON = "Docker containers stopped over 30 days ago, holding no data"


def docker_commands(sock):
    """The only Docker commands the weekly pass ever runs, against the daemon at `sock`: build cache unused for
    7 days, unused images built over 30 days ago (Docker only knows when an image was built, not when it was
    pulled or last used, so an old pinned image nothing uses goes too; it re-downloads or rebuilds; an image a container
    still uses, even a stopped one, is never removed), and dangling images. Never volumes, never
    running containers, no `system prune`. Without the image rule, old tagged images piled up for good.
    Tested in tests/test_weekly_clean.py."""
    base = ["-H", f"unix://{sock}"]
    return [
        (base + ["builder", "prune", "--force", "--filter", f"until={BUILD_CACHE_AGE}"], "Docker build cache"),
        (base + ["image", "prune", "--all", "--force", "--filter", f"until={STALE_AGE}"],
         "Docker images unused and over 30 days old"),
        (base + ["image", "prune", "--force"], "Docker dangling images"),
    ]


def stale_containers(lines, now=None):
    """Candidates (narrowed by long_stopped): stopped containers created over 30 days ago that hold no volume, from
    `docker ps -a` lines
    "ID<TAB>CreatedAt<TAB>Mounts". One with a volume is kept: it's usually a database that treehouse stopped for
    being idle (sbdbidle.py) or someone stopped, and removing it would cut it off from its data (an anonymous
    volume can't be found again; even a named one needs the original command). `docker container prune` can't
    tell them apart, so the weekly pass removes containers one by one instead."""
    import datetime
    now = now or time.time()
    limit = int(STALE_AGE.rstrip("h")) * 3600
    out = []
    for ln in lines:
        parts = ln.split("\t")
        if len(parts) < 3 or parts[2].strip():
            continue
        try:
            created = datetime.datetime.strptime(" ".join(parts[1].split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            continue
        if now - created > limit:
            out.append(parts[0].strip())
    return out


def long_stopped(info, now=None):
    """Of `docker inspect` output for the candidates above, the IDs stopped (or never started) over 30 days ago that
    aren't a database: creation age alone says nothing about when a container was last used, and a database run
    without a volume keeps its data inside its own container."""
    import datetime
    from sbrunning import DB_RE
    now = now or time.time()
    limit = int(STALE_AGE.rstrip("h")) * 3600
    out = []
    for c in info if isinstance(info, list) else []:
        st, cfg = c.get("State") or {}, c.get("Config") or {}
        if DB_RE.search(f"{cfg.get('Image') or ''} {c.get('Name') or ''}"):
            continue
        when = st.get("FinishedAt") or ""
        if when.startswith("0001-"):            # never ran: judge by when it was made
            when = c.get("Created") or ""
        try:
            t = datetime.datetime.strptime(when.split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            continue
        if now - t > limit and c.get("Id"):
            out.append(c["Id"])
    return out


def _sock_ok(sock):
    st = sbclean._lstat(sock)
    return st is not None and stat.S_ISSOCK(st.st_mode) and os.access(sock, os.R_OK | os.W_OK)


def _docker(exe, args, timeout=600):
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/"),
                                "DOCKER_CLI_HINTS": "false"})
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def _docker_estimate(exe, sock):
    """Dry run: (build cache reclaimable, dangling image bytes). Build cache isn't filtered by age here, so it's an
    upper bound."""
    base = ["-H", f"unix://{sock}"]
    rc, out, _ = _docker(exe, base + ["system", "df", "--format", "{{.Type}}\t{{.Reclaimable}}"], 120)
    build = 0
    for line in out.splitlines() if rc == 0 else []:
        t, _, rec = line.partition("\t")
        if t.strip() == "Build Cache":
            build = parse_size(rec.split("(")[0])
    rc, out, _ = _docker(exe, base + ["image", "ls", "--filter", "dangling=true", "--format", "{{.Size}}"], 120)
    dangling = sum(parse_size(s) for s in out.split()) if rc == 0 else 0
    return build, dangling


TOTAL_RE = re.compile(r"Total(?: reclaimed space)?:\s*([\d.]+\s*[kKMGTP]?i?B)")


def docker_pass(sock, dry, label):
    """Run (or estimate) docker_commands against `sock`. Never starts a daemon: a missing or unusable socket is
    skipped silently."""
    exe = docker_bin()
    if not exe or not _sock_ok(sock):
        return []
    rc, _, err = _docker(exe, ["-H", f"unix://{sock}", "version", "--format", "{{.Server.Version}}"], 30)
    if rc != 0:     # daemon not answering: leave it alone, and say so
        return [{"path": f"{label}: docker", "bytes": 0, "reason": "Docker couldn't be asked", "error": err.strip()[-200:] or f"exit {rc}"}]
    rows = []
    rc, out, _ = _docker(exe, ["-H", f"unix://{sock}", "ps", "-a", "--filter", "status=exited", "--filter",
                               "status=created", "--filter", "status=dead", "--format",
                               "{{.ID}}\t{{.CreatedAt}}\t{{.Mounts}}"], 120)
    stale = stale_containers(out.splitlines()) if rc == 0 else []
    if stale:
        rc, out, _ = _docker(exe, ["-H", f"unix://{sock}", "inspect", *stale], 120)
        try:
            stale = long_stopped(json.loads(out)) if rc == 0 else []
        except ValueError:
            stale = []
    if dry:
        build, dangling = _docker_estimate(exe, sock)
        for (args, reason), n in zip(docker_commands(sock), (build, 0, dangling)):
            rows.append({"path": f"{label}: docker {' '.join(args[2:])}", "bytes": n, "reason": reason, "est": 1})
        if stale:
            rows.append({"path": f"{label}: docker rm ({len(stale)} containers)", "bytes": 0, "est": 1,
                         "reason": CONTAINERS_REASON})
        return rows
    if stale:
        rc, out, err = _docker(exe, ["-H", f"unix://{sock}", "container", "rm", *stale])
        row = {"path": f"{label}: docker rm ({len(stale)} containers)", "bytes": 0,
               "reason": CONTAINERS_REASON}
        if rc != 0:
            row["error"] = (err or out).strip()[-200:]
        rows.append(row)
    for args, reason in docker_commands(sock):
        rc, out, err = _docker(exe, args)
        m = TOTAL_RE.search(out)
        row = {"path": f"{label}: docker {' '.join(args[2:])}", "bytes": parse_size(m.group(1)) if m else 0,
               "reason": reason}
        if rc != 0:
            row["error"] = (err or out).strip()[-200:]
        rows.append(row)
    return rows


# ---------- uv / pnpm ----------

def _native(home, name, args, rel, dry, reason, est_bytes=0):
    d = os.path.join(home, rel)
    exe, path = sbclean._tool(home, name)
    if not exe or not sbclean._is_real_dir(d) or safe_target(d, home):
        return []
    if dry:  # uv and pnpm can't say beforehand what a prune frees ("unknown"); a full clean frees est_bytes
        return [{"path": f"{name} {' '.join(args)}", "bytes": est_bytes, "reason": reason, "est": 1,
                 **({} if est_bytes else {"unknown": 1})}]
    before = sbclean.freeable_size(d)
    try:
        subprocess.run([exe, *args], cwd=home, env={**os.environ, "PATH": path, "UV_LOCK_TIMEOUT": "30"},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=900, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [{"path": f"{name} {' '.join(args)}", "bytes": 0, "reason": reason, "error": str(e)[:200]}]
    return [{"path": f"{name} {' '.join(args)}", "bytes": max(0, before - sbclean.freeable_size(d)), "reason": reason}]


def native_pruners(home, plan, running, dry):
    rows = []
    uv = os.path.join(home, UV_DIR)
    if "uv" not in running and sbclean._is_real_dir(uv):
        size = sbclean.freeable_size(uv)  # what projects share stays on the disk, and new installs link to it
        if size > float(plan.get("uv_clean_gb", 10)) * (1 << 30):
            rows += _native(home, "uv", ["cache", "clean"], UV_DIR, dry, "uv cache (over the size cap)", size)
        else:
            rows += _native(home, "uv", ["cache", "prune"], UV_DIR, dry, "uv cache prune")
    if "pnpm" not in running:
        rows += _native(home, "pnpm", ["store", "prune"], PNPM_STORE, dry, "pnpm store prune")
    return rows


# ---------- the passes ----------

def run_user(plan):
    """One account's weekly pass, run AS that account. plan: {"dry_run": bool, "uv_clean_gb": number}; with
    "only_mirrors" just the project copies (the janitor's run on a low disk: caches in daily use stay)."""
    home = os.path.expanduser("~")
    dry = bool(plan.get("dry_run"))
    in_use = sbclean.my_paths()
    if plan.get("only_mirrors"):
        rows = mirror_pass(home, plan, dry, in_use)
        return {"deleted": rows, "freed": sum(r["bytes"] for r in rows), "dry_run": dry}
    running = running_tools()
    rows = []
    for path, reason in select_targets(home, running=running, in_use=in_use):
        if safe_target(path, home):  # checked again right before deleting
            continue
        try:
            rows.append({"path": path, "bytes": sbclean.remove(path, dry), "reason": reason})
        except OSError as e:
            rows.append({"path": path, "bytes": 0, "reason": reason, "error": str(e)[:200]})
    rows += mirror_pass(home, plan, dry, in_use)
    rows += native_pruners(home, plan, running, dry)
    rows += docker_pass(f"/run/user/{os.getuid()}/docker.sock", dry, "your Docker")
    return {"deleted": rows, "freed": sum(r["bytes"] for r in rows), "dry_run": dry}


def journal_pass(plan, dry):
    keep_days = int(plan.get("journal_keep_days", 40))
    max_size = str(plan.get("journal_max_size", "5G"))
    args = [f"--vacuum-time={keep_days}d", f"--vacuum-size={max_size}"]
    label = f"journal: journalctl {' '.join(args)}"
    if dry:
        try:
            out = subprocess.run(["journalctl", "--disk-usage"], capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        m = re.search(r"take up ([\d.]+[KMGT]?)", out)
        used = parse_size(m.group(1)) if m else 0
        return [{"path": label, "bytes": max(0, used - parse_size(max_size)), "reason": "journal over the size cap"
                 if used > parse_size(max_size) else "journal entries older than the cap", "est": 1}]
    try:
        r = subprocess.run(["journalctl", *args], capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [{"path": label, "bytes": 0, "reason": "journal trim", "error": str(e)[:200]}]
    freed = sum(parse_size(x) for x in re.findall(r"freed ([\d.]+[KMGT]?)", r.stdout + r.stderr))
    row = {"path": label, "bytes": freed, "reason": "journal trim"}
    if r.returncode != 0:
        row["error"] = r.stderr.strip()[-200:]
    return [row]


def run_root(plan):
    """Root's part: the rootful Docker daemon (if any) and the system journal."""
    dry = bool(plan.get("dry_run"))
    rows = docker_pass("/var/run/docker.sock", dry, "system Docker")
    rows += journal_pass(plan, dry)
    return {"deleted": rows, "freed": sum(r["bytes"] for r in rows), "dry_run": dry}


def summarize(rows, dry, human):
    """Human lines, one per reason (a pass can clear hundreds of folders of one kind)."""
    groups = {}
    for r in rows:
        g = groups.setdefault(r["reason"], {"n": 0, "bytes": 0, "est": False, "unknown": False, "errors": [],
                                            "path": r["path"]})
        g["n"] += 1
        g["bytes"] += r.get("bytes") or 0
        g["est"] |= bool(r.get("est"))
        g["unknown"] |= bool(r.get("unknown"))
        if r.get("error"):
            g["errors"].append(str(r["error"]))
    verb = "would free" if dry else "freed"
    out = []
    for reason, g in groups.items():
        size = "unknown" if g["unknown"] and not g["bytes"] else \
            ("about " if g["est"] and g["bytes"] else "") + human(g["bytes"])
        what = g["path"] if g["n"] == 1 else f"{g['n']} items, e.g. {g['path']}"
        err = f"  [failed: {g['errors'][0][:200]}]" if g["errors"] else ""
        out.append(f"{verb} {size:>10}  {reason}: {what}{err}")
    return out


# ---------- schedule ----------

def weekday(cfg):
    d = str(cfg.get("WEEKLY_CLEAN_DAY") or "Sun").strip()[:3].capitalize()
    return d if d in DAYS else "Sun"


def enabled(cfg):
    return str(cfg.get("WEEKLY_CLEAN", "1")).strip() not in ("0", "", "off", "no", "false")


def due(cfg, last, now=None):
    """Due on WEEKLY_CLEAN_DAY once it's been 6+ days, or any day once it's 8+ days overdue (the machine was off that
    day, or the account's agent was busy every time). An account never cleaned waits for the day."""
    now = time.time() if now is None else now
    if not enabled(cfg) or now - (last or 0) < 6 * DAY:
        return False
    return time.strftime("%a", time.localtime(now)) == weekday(cfg) or bool(last and now - last > 8 * DAY)


def plan_from(cfg, dry, low=False):
    """low: the disk has less than DISK_LOW_FREE_PCT free. MIRROR_KEEP_DAYS=0 (never) holds then too."""
    try:
        keep = max(0.0, float(cfg.get("MIRROR_KEEP_DAYS", 7)))
    except (TypeError, ValueError):
        keep = 7.0
    if low:
        keep = min(keep, MIRROR_LOW_DAYS)
    return {"dry_run": bool(dry), "uv_clean_gb": float(cfg.get("UV_CACHE_CLEAN_GB") or 10), "mirror_keep_days": keep,
            "journal_keep_days": int(cfg.get("JOURNAL_KEEP_DAYS") or 40),
            "journal_max_size": str(cfg.get("JOURNAL_MAX_SIZE") or "5G")}


REASONS = ({r for _, r, _ in DIR_TARGETS} | {r for _, r, _ in AGED_TARGETS}
           | {r for _a, r in docker_commands("x")}   # the same list docker_pass runs: never out of step
           | {MIRROR_REASON, "old Playwright build", "uv cache (over the size cap)", "uv cache prune", "pnpm store prune",
              CONTAINERS_REASON, "Docker couldn't be asked", "journal trim", "journal over the size cap", "journal entries older than the cap"})


def by_reason(rows):
    """{reason: bytes freed}. Reasons outside REASONS (a reply from code running as a friend could say anything)
    are counted as "other", since this goes into the world-readable event log."""
    out = {}
    for r in rows:
        if r.get("bytes"):
            k = r["reason"] if r["reason"] in REASONS else "other"
            out[k] = out.get(k, 0) + r["bytes"]
    return out
